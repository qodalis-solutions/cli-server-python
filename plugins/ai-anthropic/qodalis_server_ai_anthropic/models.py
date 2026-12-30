"""The capability table of the Anthropic provider: what the models are known to do, keyed by model id.  The values come from the Claude API documentation
as read on 2026-12-30 (models overview, pricing and prompt caching, effort, structured outputs, vision and PDF pages); the Models API (``GET /v1/models``) lists
which ids a key can use and the real limits, and ``models()`` lets its numbers win over the ones here.  Prices are per million tokens, in USD.  The same
table as the Node server's."""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from typing import Any, Optional

AiModelInfo = dict[str, Any]

M = 1_000_000
K = 1_000


@dataclass(frozen=True)
class Row:
    #: The id; a dated snapshot of it (``<id>-20251001``) matches too.
    id: str
    title: str
    context_window: int
    max_output: int
    #: Thinks adaptively and takes an effort level (``thinking: {type: adaptive}``, ``output_config.effort``).
    reasoning: bool
    input: float
    output: float
    #: Reading from the cache costs this much per million tokens (0.1x the input price, 0.05x or 0.025x on some models).
    cache_read: float


#: Prices: pricing and prompt-caching pages.  A 5-minute cache write costs 1.25x the input price.  Claude Haiku 5.5 is "from" $0.10 / $0.50 (more beyond 100K tokens of prompt).
ROWS: list[Row] = [
    Row("claude-fable-5-2", "Claude Fable 5.2", M, 128 * K, True, 8, 40, 0.2),
    Row("claude-fable-5-1", "Claude Fable 5.1", M, 128 * K, True, 10, 50, 0.25),
    Row("claude-fable-5", "Claude Fable 5", M, 128 * K, True, 10, 50, 1),
    Row("claude-opus-5-6", "Claude Opus 5.6", M, 128 * K, True, 4, 20, 0.2),
    Row("claude-opus-5-5", "Claude Opus 5.5", M, 128 * K, True, 4, 20, 0.2),
    Row("claude-opus-5", "Claude Opus 5", M, 128 * K, True, 5, 25, 0.5),
    Row("claude-opus-4-8", "Claude Opus 4.8", M, 128 * K, True, 5, 25, 0.5),
    Row("claude-opus-4-7", "Claude Opus 4.7", M, 128 * K, True, 5, 25, 0.5),
    Row("claude-opus-4-6", "Claude Opus 4.6", M, 128 * K, True, 5, 25, 0.5),
    # Extended thinking only (a fixed budget): not the adaptive thinking this provider asks for
    Row("claude-opus-4-5", "Claude Opus 4.5", 200 * K, 64 * K, False, 5, 25, 0.5),
    Row("claude-sonnet-5-6", "Claude Sonnet 5.6", M, 128 * K, True, 2, 10, 0.1),
    Row("claude-sonnet-5-5", "Claude Sonnet 5.5", M, 128 * K, True, 2, 10, 0.1),
    Row("claude-sonnet-5", "Claude Sonnet 5", M, 128 * K, True, 2, 10, 0.2),
    Row("claude-sonnet-4-6", "Claude Sonnet 4.6", M, 128 * K, True, 3, 15, 0.3),
    Row("claude-haiku-5-5", "Claude Haiku 5.5", M, 128 * K, True, 0.1, 0.5, 0.01),
    Row("claude-haiku-4-5", "Claude Haiku 4.5", 200 * K, 64 * K, False, 1, 5, 0.1),
]


def _round(n: float) -> float:
    return math.floor(n * 1e6 + 0.5) / 1e6


def _capabilities_of(row: Row) -> dict[str, Any]:
    return {
        "tools": True,
        "parallelTools": True,
        "streaming": True,
        "images": True,
        "files": True,
        "reasoning": row.reasoning,
        "structuredOutput": True,
        "promptCaching": True,
        "contextWindow": row.context_window,
        "maxOutput": row.max_output,
        "prices": {"input": row.input, "output": row.output, "cacheRead": row.cache_read, "cacheWrite": _round(row.input * 1.25), "currency": "USD"},
    }


_MATCHERS = [(row, re.compile(rf"^{re.escape(row.id)}(?:-\d{{8}})?$")) for row in ROWS]


def _row_of(model_id: str) -> Optional[Row]:
    return next((row for row, pattern in _MATCHERS if pattern.match(model_id)), None)


def model_capabilities(model_id: str) -> Optional[dict[str, Any]]:
    """The capabilities the table gives a model id, ``None`` for an id it does not know."""
    row = _row_of(model_id)
    return _capabilities_of(row) if row else None


def model_title(model_id: str) -> Optional[str]:
    row = _row_of(model_id)
    return row.title if row else None


def anthropic_capabilities() -> list[AiModelInfo]:
    """Every model of the table (what ``models()`` offers when the API cannot list)."""
    return [{"id": row.id, "title": row.title, "capabilities": _capabilities_of(row), "listed": "table"} for row in ROWS]


def _positive(n: Any) -> Optional[float]:
    return n if isinstance(n, (int, float)) and not isinstance(n, bool) and math.isfinite(n) and n > 0 else None


def unknown_capabilities(api: dict[str, Any]) -> dict[str, Any]:
    """What a model the table does not know gets: no tools (so it cannot be the assistant model until an administrator adds it by hand), what the API says
    about images, PDFs and structured outputs."""
    caps = api.get("capabilities") if isinstance(api.get("capabilities"), dict) else {}

    def supported(name: str) -> bool:
        entry = caps.get(name)
        return isinstance(entry, dict) and entry.get("supported") is True

    return {
        "tools": False,
        "parallelTools": False,
        "streaming": True,
        "images": supported("image_input"),
        "files": supported("pdf_input"),
        "reasoning": False,
        "structuredOutput": supported("structured_outputs"),
        "promptCaching": False,
        "contextWindow": _positive(api.get("max_input_tokens")) or 200 * K,
        "maxOutput": _positive(api.get("max_tokens")) or 4096,
    }


def model_from_api(api: dict[str, Any]) -> AiModelInfo:
    """A model of the API list with its capabilities: the table's, its numbers replaced by the API's where it gives them."""
    known = model_capabilities(api["id"])
    if known:
        capabilities = {**known, "contextWindow": _positive(api.get("max_input_tokens")) or known["contextWindow"], "maxOutput": _positive(api.get("max_tokens")) or known["maxOutput"]}
    else:
        capabilities = unknown_capabilities(api)
    return {"id": api["id"], "title": api.get("display_name") or model_title(api["id"]) or api["id"], "capabilities": capabilities, "listed": "api"}
