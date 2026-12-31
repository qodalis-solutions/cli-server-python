"""The tools the plugin gives the model itself (spec section 4.5): ``tools_search``, ``guide_search`` and ``guide_read``.  They are not server tools (they
are not registered with the tool service, so the MCP endpoint does not list them); their class is read.

``assistant-guide.json`` is a byte copy of the Node plugin's (written by ``web-cli/tools/build-assistant-guide.js`` from ``web-cli/docs/assistant``)."""

from __future__ import annotations

import json
import os
import re
from typing import Any, Optional, Sequence

from .tool_list import AiToolInfo

GuideTopic = dict[str, str]


def _load_guide() -> list[GuideTopic]:
    with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "assistant-guide.json"), encoding="utf-8") as f:
        return json.load(f)


#: The guide bundled with the plugin.
BUNDLED_GUIDE: list[GuideTopic] = _load_guide()

#: The most tools ``tools_search`` answers with, and the most a conversation keeps loaded.
TOOLS_SEARCH_LIMIT = 12
#: The most ``tools_search`` may be asked for.
TOOLS_SEARCH_MAX = 20
#: The characters of a tool's description in the answer of ``tools_search``.
TOOLS_SEARCH_DESCRIPTION = 200
MAX_LOADED_TOOLS = 40


def _info(name: str, description: str, properties: dict[str, Any], required: list[str]) -> AiToolInfo:
    return {"name": name, "description": description, "inputSchema": {"type": "object", "properties": properties, "required": required, "additionalProperties": False},
            "requiredPermissions": [], "annotations": {"readOnlyHint": True}, "provider": "ai", "hasPreview": False}


BUILTIN_TOOLS: list[AiToolInfo] = [
    _info("tools_search", "Finds tools of this server by words of their name, description or plugin. The result lists their names and descriptions, and the tools are callable from your next step. "
          "Use it when the tool you need is not in your list.",
          {"query": {"type": "string", "description": "Words to look for"}, "limit": {"type": "integer", "description": f"The most tools to return (default {TOOLS_SEARCH_LIMIT})"}}, ["query"]),
    _info("guide_search", "Searches the operator guide (how to do common requests on this server) for words; returns the matching topics.",
          {"query": {"type": "string", "description": "Words to look for"}}, ["query"]),
    _info("guide_read", "Reads one topic of the operator guide by its topic id.", {"topic": {"type": "string", "description": "The topic id from guide_search"}}, ["topic"]),
]

BUILTIN_NAMES: list[str] = [t["name"] for t in BUILTIN_TOOLS]


def _guide_words(text: str) -> list[str]:
    """The words of a guide search: split on white space only, as the guide always did."""
    return [w for w in text.lower().split() if w]


def _words(text: str) -> list[str]:
    """The words of a text: lower case, split on anything that is not a letter or a digit, the ones of one character dropped."""
    return [w for w in re.split(r"[\W_]+", text.lower()) if len(w) >= 2]


def _forms(word: str) -> list[str]:
    """The forms a query word is looked for in: itself, and without its final ``s`` when it is longer than 3 characters."""
    return [word, word[:-1]] if len(word) > 3 and word.endswith("s") else [word]


def _score_of(tool: AiToolInfo, wanted: Sequence[str]) -> int:
    """Per word 3 for a segment of the name (split on ``_``) or the provider id, else 2 for the name, else 1 for the description."""
    name = tool["name"].lower()
    segments = name.split("_")
    provider = tool["provider"].lower()
    description = tool["description"].lower()
    score = 0
    for word in wanted:
        forms = _forms(word)
        if any(x in segments or x == provider for x in forms):
            score += 3
        elif any(x in name for x in forms):
            score += 2
        elif any(x in description for x in forms):
            score += 1
    return score


def rank_tools(query: str, limit: int, visible: Sequence[AiToolInfo]) -> list[tuple[AiToolInfo, int]]:
    """The tools matching at least one word of the query with their scores: the highest score first, then by name; at most ``limit``."""
    wanted = _words(query)
    scored = [(tool, _score_of(tool, wanted)) for tool in visible]
    scored = [s for s in scored if s[1] > 0]
    scored.sort(key=lambda s: (-s[1], s[0]["name"]))
    return scored[:limit]


def search_tools(query: str, limit: int, visible: Sequence[AiToolInfo]) -> list[AiToolInfo]:
    """The tools matching the query, best first; at most ``limit``."""
    return [t for t, _ in rank_tools(query, limit, visible)]


def _stem(w: str) -> str:
    """A word without its plural ``s`` (longer than 3 characters), so ``report`` finds the topic ``reports`` and the other way round."""
    return w[:-1] if len(w) > 3 and w.endswith("s") else w


def pick_guide_topic(message: str, guide: Sequence[GuideTopic]) -> Optional[GuideTopic]:
    """The guide topic that fits the person's message best: per word of the message (the word rules of ``rank_tools``) 3 when it equals the topic id or a
    word of its title, else 1 when the topic text contains it; the best topic with a score of 3 or more (ties: topic id, ordinal), never ``overview``."""
    wanted = _words(message)
    best: Optional[tuple[GuideTopic, int]] = None
    for topic in guide:
        if topic["topic"] == "overview":
            continue
        ident = _stem(topic["topic"].lower())
        title = [_stem(w) for w in _words(topic["title"])]
        text = topic["text"].lower()
        score = 0
        for word in wanted:
            forms = _forms(word)
            if any(_stem(x) == ident or _stem(x) in title for x in forms):
                score += 3
            elif any(x in text for x in forms):
                score += 1
        if score < 3:
            continue
        if best is None or score > best[1] or (score == best[1] and topic["topic"] < best[0]["topic"]):
            best = (topic, score)
    return best[0] if best else None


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
        found = search_tools(query, min(int(limit), TOOLS_SEARCH_MAX), visible)
        if not found:
            return {"text": f'No tool matches "{query}". Try other words, or one word of the area (for example "flows").', "isError": False, "loaded": []}

        def cut(d: str) -> str:
            return d[:TOOLS_SEARCH_DESCRIPTION - 1] + "…" if len(d) > TOOLS_SEARCH_DESCRIPTION else d

        lines = [f"{t['name']}: {cut(t['description'])}" for t in found]
        return {"text": "\n".join([f"Found {len(found)} tools; they are in your list from your next step:", *lines]), "isError": False, "loaded": [t["name"] for t in found]}
    if name == "guide_search":
        if not query:
            return _error("Invalid arguments for tool guide_search: argument 'query' must be a non-empty string")
        wanted = _guide_words(query)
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
