"""Which tools the model gets (spec section 4.5): the visible ones filtered by the settings, then, past 40, a selection.  Pure functions; the vectors file
(``toolList``) holds the cases the three servers share.  A tool is a dict (``name``, ``description``, ``inputSchema``, ``requiredPermissions``,
``annotations?``, ``provider``, ``hasPreview``)."""

from __future__ import annotations

from typing import Any, Mapping, Optional, Sequence

AiToolInfo = dict[str, Any]

#: The most tools listed to the model before it has to search for the others.
MAX_LISTED_TOOLS = 40
#: The shell tools: they are left out of the list unless the setting ``shell`` is on.
SHELL_TOOLS = ["shell_run", "shell_start", "shell_read", "shell_stop"]


def matches_list(name: str, entries: Sequence[str]) -> bool:
    """A list entry matches a name when they are equal, or the entry ends in ``*`` and is a prefix of the name; case is ignored."""
    n = name.lower()
    for entry in entries:
        e = entry.lower()
        if (n.startswith(e[:-1]) if e.endswith("*") else n == e):
            return True
    return False


def filter_visible(tools: Sequence[AiToolInfo], settings: Mapping[str, Any]) -> list[AiToolInfo]:
    """The visible tools after the settings: the allow-list ``tools`` (empty: all), then ``exclude``, and no shell tool unless ``shell``."""
    out: list[AiToolInfo] = []
    for t in tools:
        if not settings["shell"] and t["name"] in SHELL_TOOLS:
            continue
        if settings["tools"] and not matches_list(t["name"], settings["tools"]):
            continue
        if matches_list(t["name"], settings["exclude"]):
            continue
        out.append(t)
    return out


def select_tools(*, visible: Sequence[AiToolInfo], builtin: Sequence[AiToolInfo], page_plugin: Optional[str] = None, loaded: Sequence[str] = ()) -> list[AiToolInfo]:
    """The tools of one model call.  Up to 40 visible: all of them and the built-ins.  More: the built-ins, ``server_info``, the tools of the provider
    that owns the current page, and the tools the conversation loaded (the ones no longer visible are dropped).  Sorted by name (ordinal) so the prompt
    prefix is stable."""
    chosen: dict[str, AiToolInfo] = {}

    def add(t: AiToolInfo) -> None:
        chosen.setdefault(t["name"], t)

    for t in builtin:
        add(t)
    if len(visible) <= MAX_LISTED_TOOLS:
        for t in visible:
            add(t)
    else:
        for t in visible:
            if t["name"] == "server_info" or (page_plugin is not None and t["provider"] == page_plugin) or t["name"] in loaded:
                add(t)
    return sorted(chosen.values(), key=lambda t: t["name"])


#: The built-ins are not counted in the areas.
_BUILTIN_TOOL_NAMES = ("tools_search", "guide_search", "guide_read")
#: The most single tools named in the areas text.
MAX_SINGLE_TOOLS = 30


def tool_areas(visible: Sequence[AiToolInfo]) -> Optional[str]:
    """The areas of the visible tools for the instructions; ``None`` when all of them are listed anyway (at most ``MAX_LISTED_TOOLS``).  The area of a tool is
    its name up to the first ``_``; areas of two or more tools come as ``name count`` (count descending, then name), the single ones as a list of names."""
    if len(visible) <= MAX_LISTED_TOOLS:
        return None
    counts: dict[str, int] = {}
    for t in visible:
        if t["name"] in _BUILTIN_TOOL_NAMES:
            continue
        area = t["name"].split("_", 1)[0].lower()
        counts[area] = counts.get(area, 0) + 1
    many = sorted(((a, n) for a, n in counts.items() if n >= 2), key=lambda x: (-x[1], x[0]))
    singles = sorted(a for a, n in counts.items() if n == 1)
    if not many and not singles:
        return None
    text = f"Tools of this server by area (find and load them with tools_search): {', '.join(f'{a} {n}' for a, n in many)}."
    if singles:
        text += f" Single tools: {', '.join(singles[:MAX_SINGLE_TOOLS])}{', …' if len(singles) > MAX_SINGLE_TOOLS else ''}."
    return text
