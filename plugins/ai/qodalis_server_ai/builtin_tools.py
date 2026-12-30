"""The tools the plugin gives the model itself (spec section 4.5): ``tools_search``, ``guide_search`` and ``guide_read``.  They are not server tools (they
are not registered with the tool service, so the MCP endpoint does not list them); their class is read.

``assistant-guide.json`` is a byte copy of the Node plugin's (written by ``web-cli/tools/build-assistant-guide.js`` from ``web-cli/docs/assistant``)."""

from __future__ import annotations

import json
import os
from typing import Any, Optional, Sequence

from .tool_list import AiToolInfo

GuideTopic = dict[str, str]


def _load_guide() -> list[GuideTopic]:
    with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "assistant-guide.json"), encoding="utf-8") as f:
        return json.load(f)


#: The guide bundled with the plugin.
BUNDLED_GUIDE: list[GuideTopic] = _load_guide()

#: The most tools ``tools_search`` answers with, and the most a conversation keeps loaded.
TOOLS_SEARCH_LIMIT = 8
MAX_LOADED_TOOLS = 40


def _info(name: str, description: str, properties: dict[str, Any], required: list[str]) -> AiToolInfo:
    return {"name": name, "description": description, "inputSchema": {"type": "object", "properties": properties, "required": required, "additionalProperties": False},
            "requiredPermissions": [], "annotations": {"readOnlyHint": True}, "provider": "ai", "hasPreview": False}


BUILTIN_TOOLS: list[AiToolInfo] = [
    _info("tools_search", "Finds tools of this server by words of their name, description or plugin, and adds them to your tool list from the next step. "
          "Use it when the tool you need is not in your list.",
          {"query": {"type": "string", "description": "Words to look for"}, "limit": {"type": "integer", "description": f"The most tools to return (default {TOOLS_SEARCH_LIMIT})"}}, ["query"]),
    _info("guide_search", "Searches the operator guide (how to do common requests on this server) for words; returns the matching topics.",
          {"query": {"type": "string", "description": "Words to look for"}}, ["query"]),
    _info("guide_read", "Reads one topic of the operator guide by its topic id.", {"topic": {"type": "string", "description": "The topic id from guide_search"}}, ["topic"]),
]

BUILTIN_NAMES: list[str] = [t["name"] for t in BUILTIN_TOOLS]


def _words(text: str) -> list[str]:
    return [w for w in text.lower().split() if w]


def search_tools(query: str, limit: int, visible: Sequence[AiToolInfo]) -> list[AiToolInfo]:
    """The tools matching at least one of the words, the ones matching most words first, then by name; at most ``limit``."""
    wanted = _words(query)
    scored = []
    for tool in visible:
        hay = f"{tool['name']} {tool['description']} {tool['provider']}".lower()
        score = sum(1 for w in wanted if w in hay)
        if score > 0:
            scored.append((score, tool))
    scored.sort(key=lambda s: (-s[0], s[1]["name"]))
    return [t for _, t in scored[:limit]]


def merge_loaded(loaded: Sequence[str], found: Sequence[str]) -> list[str]:
    """The conversation's loaded tools after ``found`` were loaded: the newest last, the least recently used dropped past 40."""
    nxt = [n for n in loaded if n not in found] + list(found)
    return nxt[max(0, len(nxt) - MAX_LOADED_TOOLS):]


def _error(text: str) -> dict[str, Any]:
    return {"text": text, "isError": True}


def run_builtin(name: str, args: dict[str, Any], *, visible: Sequence[AiToolInfo], guide: Sequence[GuideTopic]) -> dict[str, Any]:
    """Runs a built-in tool.  ``visible`` is what the person may use and the settings allow (what ``tools_search`` searches).  Gives ``text``, ``isError``
    and, for ``tools_search``, ``loaded`` (the names to add to the conversation's loaded tools)."""
    raw = args.get("query")
    query = raw.strip() if isinstance(raw, str) else ""
    if name == "tools_search":
        if not query:
            return _error("Invalid arguments for tool tools_search: argument 'query' must be a non-empty string")
        limit = TOOLS_SEARCH_LIMIT if "limit" not in args else args["limit"]
        if isinstance(limit, bool) or not isinstance(limit, (int, float)) or int(limit) != limit or limit < 1:
            return _error("Invalid arguments for tool tools_search: argument 'limit' must be a positive integer")
        found = search_tools(query, min(int(limit), 20), visible)
        if not found:
            return {"text": f'No tool matches "{query}".', "isError": False, "loaded": []}
        text = "\n\n".join(f"{t['name']} ({t['provider']})\n{t['description']}\nArguments: {json.dumps(t['inputSchema'], separators=(',', ':'), ensure_ascii=False)}" for t in found)
        return {"text": text, "isError": False, "loaded": [t["name"] for t in found]}
    if name == "guide_search":
        if not query:
            return _error("Invalid arguments for tool guide_search: argument 'query' must be a non-empty string")
        wanted = _words(query)
        hits = []
        for g in guide:
            hay = f"{g['topic']} {g['title']} {g['text']}".lower()
            score = sum(1 for w in wanted if w in hay)
            if score > 0:
                hits.append((score, sum(hay.count(w) for w in wanted), g))
        # Most words matched first, then the most mentions (so the topic about a word beats one that only names it), then the topic id
        hits.sort(key=lambda h: (-h[0], -h[1], h[2]["topic"]))
        top = hits[:5]
        return {"text": "\n".join(f"{g['topic']}: {g['title']}" for _, _, g in top) if top else f'No topic of the guide matches "{query}".', "isError": False}
    if name == "guide_read":
        t = args.get("topic")
        topic = t.strip() if isinstance(t, str) else ""
        if not topic:
            return _error("Invalid arguments for tool guide_read: argument 'topic' must be a non-empty string")
        found_topic: Optional[GuideTopic] = next((g for g in guide if g["topic"] == topic), None)
        if found_topic is not None:
            return {"text": f"{found_topic['title']}\n\n{found_topic['text']}", "isError": False}
        return _error(f"Unknown topic: {topic}. Topics: {', '.join(g['topic'] for g in guide)}")
    return _error("Unknown tool")
