"""The names a 3.0.0 install used, in one place: the first start of 3.1.0 renames what it finds under them (spec 2026-12-29-qd-rename-design), and nothing
else reads an old name.  One rule, shared by the three servers (``fixtures/upgrade/stored-names.json``): only a field whose whole value is a name the server
assigned is rewritten, matched from its start; a JSON field is parsed and only the keys ``event``, ``permission`` and ``permissions`` are rewritten; an
event's payload and text an author wrote are never changed."""

from __future__ import annotations

import json
from typing import Any

__all__ = [
    "CONFIG_PROVIDER_PREFIX", "config_provider", "event_type", "origin_source", "permission", "rewrite_document", "rewrite_document_text", "source",
]

#: The prefix of the config provider ids of 3.0.0 (``qcli.secrets``, ``qcli.data-sources``, ``qcli.connections``): ``qd.`` now.
CONFIG_PROVIDER_PREFIX = "qcli."

#: ``(old, new)`` for a stored event ``source``: a prefix match from the start of the value (an exact name or the name followed by what the plugin adds).
_SOURCE_PREFIXES = (
    ("qcli/", "qd/"),
    ("@qodalis/cli-server-plugin-", "@qodalis/server-plugin-"),
    ("qodalis-cli-server-plugin-", "qodalis-server-plugin-"),
    ("Qodalis.Cli.", "Qodalis.Server."),
)
_SOURCE_EXACT = (
    ("@qodalis/cli-server-node", "@qodalis/server-node"),
    ("qodalis-cli-server", "qodalis-server"),
    ("Qodalis.Cli", "Qodalis.Server"),
)


def source(value: str) -> str:
    """A stored event ``source`` of 3.0.0 under its new name (``qcli/users`` -> ``qd/users``, the official package names); anything else as it is."""
    for old, new in _SOURCE_PREFIXES:
        if value.startswith(old):
            return new + value[len(old):]
    for old, new in _SOURCE_EXACT:
        if value == old:
            return new
    return value


def origin_source(value: str) -> str:
    """A code source id of 3.0.0 (``embedded.qodalis.cli.plugin.tasks``) under its new name; others as they are."""
    if value == "embedded.qodalis.cli" or value.startswith("embedded.qodalis.cli."):
        return "embedded.qodalis.server" + value[len("embedded.qodalis.cli"):]
    return value


def permission(value: str) -> str:
    """A permission of 3.0.0 under its new name: the resource ``dashboard`` is ``console`` (``dashboard:install`` -> ``console:install``, ``dashboard:*`` ->
    ``console:*``); any other permission (``dashboards:view``) as it is."""
    trimmed = value.strip()
    colon = trimmed.find(":")
    resource = trimmed if colon < 0 else trimmed[:colon]
    return "console" + trimmed[len(resource):] if resource.lower() == "dashboard" else value


def event_type(value: str) -> str:
    """An event type or pattern of 3.0.0 under its new name (``dashboard:extensions-changed`` -> ``console:extensions-changed``)."""
    return permission(value)


def config_provider(value: str) -> str:
    """A config provider id of 3.0.0 under its new name (``qcli.secrets`` -> ``qd.secrets``); others (``acme.qcli.secrets``) as they are."""
    return "qd." + value[len(CONFIG_PROVIDER_PREFIX):] if value.startswith(CONFIG_PROVIDER_PREFIX) else value


def rewrite_document(node: Any) -> bool:
    """Rewrites, in place, the names of 3.0.0 inside a parsed stored document (a flow's draft, a published definition, a custom action, the runners, the
    stored settings): a ``permissions`` list holds permissions, ``permission`` is one, ``event`` is an event type; nothing else changes.  Answers whether
    it changed anything."""
    changed = False
    if isinstance(node, dict):
        for key in list(node):
            value = node[key]
            if isinstance(value, str) and key in ("permission", "event"):
                renamed = permission(value) if key == "permission" else event_type(value)
                if renamed != value:
                    node[key] = renamed
                    changed = True
            elif key == "permissions" and isinstance(value, list):
                for i, item in enumerate(value):
                    if isinstance(item, str) and permission(item) != item:
                        value[i] = permission(item)
                        changed = True
            else:
                changed |= rewrite_document(value)
    elif isinstance(node, list):
        for item in node:
            changed |= rewrite_document(item)
    return changed


def rewrite_document_text(text: str) -> str:
    """The text of a stored document with ``rewrite_document`` applied; the same text when nothing changes or it is not JSON."""
    try:
        node = json.loads(text)
    except ValueError:
        return text
    return json.dumps(node, ensure_ascii=False, separators=(",", ":")) if rewrite_document(node) else text
