"""The own-settings guard (spec section 4.5): a call whose target is the configuration of the plugins ``ai`` or ``ai-*`` is refused before any approval.
It keeps the assistant from loosening its own lists by mistake or because a tool result told it to; it is not the security boundary (the person's
permissions and the approval are)."""

from __future__ import annotations

import re
from typing import Any, Mapping

#: What the model gets for a refused call.
OWN_SETTINGS_MESSAGE = "The assistant cannot change its own settings."

_OWN_ID = re.compile(r"^ai(-.+)?\Z", re.IGNORECASE)
#: Tools and command forms that write settings: the ``config_*``, ``plugins_settings_*`` and ``admin_plugins_settings*`` ones that are not a read.
_READS = re.compile(r"_(get|list|show|read|schema|info)\Z")
_SETTINGS_TOOL = re.compile(r"^(config_|plugins_settings|admin_plugins_settings)")


def _is_settings_tool(tool: str) -> bool:
    return bool(_SETTINGS_TOOL.match(tool)) and not _READS.search(tool)


def targets_own_settings(tool: str, args: Mapping[str, Any]) -> bool:
    """True when the call targets the settings of an ``ai`` plugin: the argument ``provider``, ``section``, ``plugin`` or ``id`` names one, or the first
    word of ``value`` (a command tool's positional input, ``<provider>.<section>.<key> <value>`` or ``<plugin> ...``) starts its path with one.  Only the
    provider and section parts of a path count, never the key."""
    if not _is_settings_tool(tool):
        return False
    targets: list[str] = []
    for key in ("provider", "section", "plugin", "id"):
        v = args.get(key)
        if isinstance(v, str):
            targets.append(v.strip())
    for key in ("value", "path"):
        v = args.get(key)
        if isinstance(v, str):
            words = v.strip().split()
            targets.extend((words[0] if words else "").split(".")[:2])
    return any(_OWN_ID.match(t) for t in targets)
