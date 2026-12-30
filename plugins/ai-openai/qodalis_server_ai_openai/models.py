"""The capability table of the OpenAI provider: what the models are known to do through Chat Completions, keyed by model id.  The values come from the OpenAI
documentation as read on 2026-12-30 (the model pages of developers.openai.com/api/docs/models, the pricing page, the function calling, structured outputs and
reasoning guides and the OpenAPI description of the API); ``GET {baseUrl}/models`` lists which ids a key can use.  Models documented as shut down are not in it.
Prices are per million tokens in USD, the "short context" rates (a request of more than 272K input tokens costs more); caching is automatic: cached input is
billed at the cached rate and GPT-5.6 and later also write the cache by default (the "30m write" rate, 1.25x the input price).  ``contextWindow`` is the
documented maximum INPUT (the core fits the history at 70% of it), not the full window.  A model the table does not know (a compatible endpoint's own ids, a
model newer than the table) is listed with ``tools`` false until an administrator adds it by hand.  The same table as the Node server's."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Optional

AiModelInfo = dict[str, Any]

K = 1_000
WINDOW = 1_050_000


@dataclass(frozen=True)
class Row:
    #: The id; a dated snapshot of it (``<id>-2026-04-23``) matches too.
    id: str
    title: str
    #: The documented maximum INPUT tokens of the model page (the full window minus the output), not the full window: the core fits the history at 70% of it.
    context_window: int
    max_output: int
    #: Takes ``reasoning_effort``.
    reasoning: bool
    #: Function calling through Chat Completions (GPT-6 Astra, GPT-6.1 Sol and GPT-6.1 Terra need the Responses API for it).
    tools: bool
    images: bool
    structured_output: bool
    input: float
    output: float
    #: Cached input.
    cache_read: float
    #: Chat Completions takes function calling only with ``reasoning_effort`` set to ``none`` (GPT-6 Sol, GPT-6 Luna): ``to_openai_body`` sends it when tools are in the request.
    tools_need_no_reasoning: bool = False
    #: Writing the cache (30 minutes): GPT-5.6 and later write it by default.
    cache_write: Optional[float] = None


def _modern(id_: str, title: str, input_: float, output: float, cache_read: float, *, window: int = WINDOW, max_input: Optional[int] = None, max_output: int = 128 * K,
            reasoning: bool = True, tools: bool = True, tools_need_no_reasoning: bool = False, cache_write: Optional[float] = None) -> Row:
    """A current model of the table.  ``window`` is the documented context window; the row's ``context_window`` is the documented maximum input of the model page
    (922,000 of 1.05M, 272,000 of 400K); a page that states none gets the window minus the maximum output, which is what every page that states one says."""
    return Row(id_, title, max_input if max_input is not None else window - max_output, max_output, reasoning, tools, True, True, input_, output, cache_read,
               tools_need_no_reasoning, cache_write)


ROWS: list[Row] = [
    _modern("gpt-6.3-astra", "GPT-6.3 Astra", 8, 40, 0.4, max_input=922 * K, cache_write=10),
    _modern("gpt-6.2-astra", "GPT-6.2 Astra", 8, 40, 0.4, max_input=922 * K, cache_write=10),
    _modern("gpt-6-astra", "GPT-6 Astra", 10, 50, 1, max_input=922 * K, cache_write=12.5, tools=False),
    _modern("gpt-6.2-sol", "GPT-6.2 Sol", 2, 10, 0.1, max_input=922 * K, cache_write=2.5),
    _modern("gpt-6.1-sol", "GPT-6.1 Sol", 2, 10, 0.1, max_input=922 * K, cache_write=2.5, tools=False),
    _modern("gpt-6-sol", "GPT-6 Sol", 2, 10, 0.2, max_input=922 * K, cache_write=2.5, tools_need_no_reasoning=True),
    _modern("gpt-6.1-terra", "GPT-6.1 Terra", 1, 5, 0.05, max_input=922 * K, cache_write=1.25, tools=False),
    _modern("gpt-6-luna", "GPT-6 Luna", 0.1, 0.5, 0.01, max_input=922 * K, cache_write=0.125, tools_need_no_reasoning=True),
    _modern("gpt-5.6-sol", "GPT-5.6 Sol", 5, 30, 0.5, max_input=922 * K, cache_write=6.25),
    _modern("gpt-5.6-terra", "GPT-5.6 Terra", 2, 12, 0.2, max_input=922 * K, cache_write=2.5),
    _modern("gpt-5.6-luna", "GPT-5.6 Luna", 0.2, 1.2, 0.02, max_input=922 * K, cache_write=0.25),
    _modern("gpt-5.5", "GPT-5.5", 5, 30, 0.5),
    _modern("gpt-5.4", "GPT-5.4", 2.5, 15, 0.25),
    _modern("gpt-5.4-mini", "GPT-5.4 mini", 0.75, 4.5, 0.075, window=400 * K, max_input=272 * K),
    _modern("gpt-5.4-nano", "GPT-5.4 nano", 0.2, 1.25, 0.02, window=400 * K, max_input=272 * K),
    _modern("gpt-5.2", "GPT-5.2", 1.75, 14, 0.175, window=400 * K),
    _modern("gpt-5.1", "GPT-5.1", 1.25, 10, 0.125, window=400 * K),
    # Without a reasoning step; 1,047,576 and 128,000 are the documented windows
    _modern("gpt-4.1", "GPT-4.1", 2, 8, 0.5, window=1_047_576, max_output=32_768, reasoning=False),
    _modern("gpt-4.1-mini", "GPT-4.1 mini", 0.4, 1.6, 0.1, window=1_047_576, max_output=32_768, reasoning=False),
    _modern("gpt-4o", "GPT-4o", 2.5, 10, 1.25, window=128 * K, max_output=16_384, reasoning=False),
    _modern("gpt-4o-mini", "GPT-4o mini", 0.15, 0.6, 0.075, window=128 * K, max_output=16_384, reasoning=False),
]


def _capabilities_of(row: Row) -> dict[str, Any]:
    prices: dict[str, Any] = {"input": row.input, "output": row.output}
    if row.cache_read > 0:
        prices["cacheRead"] = row.cache_read
    if row.cache_write:
        prices["cacheWrite"] = row.cache_write
    prices["currency"] = "USD"
    out: dict[str, Any] = {"tools": row.tools, "parallelTools": row.tools}
    if row.tools_need_no_reasoning:
        out["toolsNeedNoReasoning"] = True
    out.update({
        "streaming": True,
        "images": row.images,
        # A PDF goes in a ``file`` part, which the vision models take
        "files": row.images,
        "reasoning": row.reasoning,
        "structuredOutput": row.structured_output,
        # The API caches a stable prefix by itself and reports it as cached tokens; this provider sends no cache marks
        "promptCaching": False,
        "contextWindow": row.context_window,
        "maxOutput": row.max_output,
        "prices": prices,
    })
    return out


_MATCHERS = [(row, re.compile(rf"^{re.escape(row.id)}(?:-\d{{4}}-\d{{2}}-\d{{2}})?$")) for row in ROWS]


def _row_of(model_id: str) -> Optional[Row]:
    return next((row for row, pattern in _MATCHERS if pattern.match(model_id)), None)


def model_capabilities(model_id: str) -> Optional[dict[str, Any]]:
    """The capabilities the table gives a model id, ``None`` for an id it does not know."""
    row = _row_of(model_id)
    return _capabilities_of(row) if row else None


def model_title(model_id: str) -> Optional[str]:
    row = _row_of(model_id)
    return row.title if row else None


def openai_capabilities() -> list[AiModelInfo]:
    """Every model of the table (what ``models()`` offers when the endpoint cannot list)."""
    return [{"id": row.id, "title": row.title, "capabilities": _capabilities_of(row), "listed": "table"} for row in ROWS]


#: The ids of the list that are not chat models (embeddings, speech, images, moderation, realtime), which the assistant cannot use.
_NOT_CHAT = re.compile(r"embed|whisper|tts|dall-e|moderation|gpt-image|image-|transcribe|realtime|gpt-audio|gpt-live|translate|davinci|babbage|sora|rerank", re.I)


def is_chat_model_id(model_id: str) -> bool:
    return _NOT_CHAT.search(model_id) is None


def unknown_capabilities() -> dict[str, Any]:
    """What a model the table does not know gets: no tools (so it cannot be the assistant model until an administrator adds it by hand) and plain defaults."""
    return {
        "tools": False, "parallelTools": False, "streaming": True, "images": False, "files": False, "reasoning": False, "structuredOutput": False,
        "promptCaching": False, "contextWindow": 128 * K, "maxOutput": 4096,
    }


def model_from_api(api: dict[str, Any]) -> AiModelInfo:
    """A model of the API list with its capabilities: the table's, or the conservative ones of an id it does not know."""
    return {"id": api["id"], "title": model_title(api["id"]) or api["id"], "capabilities": model_capabilities(api["id"]) or unknown_capabilities(), "listed": "api"}
