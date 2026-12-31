"""The history a model call sends (spec 4.7).  The conversation's messages go as they are; when the estimated size of the request passes 70% of the model's
context window, the oldest whole turns are replaced by one summary made with the small model, kept on the conversation (``summary``, ``summaryUpTo``).
Messages are never deleted for this: the person still sees everything.  A turn is a user message with everything up to the next one, so a tool call
never ends up in the summary while its result stays (or the other way round)."""

from __future__ import annotations

import json
import math
from typing import Any, Awaitable, Callable, Optional, Sequence

from .results import MODEL_RESULT_LIMIT, model_text
from .truncate import truncate_middle


def to_model_messages(stored: Sequence[dict[str, Any]], provider_type: Optional[str] = None) -> list[dict[str, Any]]:
    """Reasoning and provider data only go back to the provider that made them; results are cut to 20000 characters."""
    out: list[dict[str, Any]] = []
    for m in stored:
        if m["role"] == "user":
            out.append({"role": "user", "parts": m["parts"]})
        elif m["role"] == "assistant":
            data = m.get("providerData")
            same = provider_type is not None and data is not None and data.get("type") == provider_type
            out.append({"role": "assistant", "parts": m["parts"] if same else [p for p in m["parts"] if p["kind"] != "reasoning"], **({"providerData": data} if same and data else {})})
        elif m.get("result"):
            r = m["result"]
            out.append({"role": "tool", "callId": r["callId"], "text": truncate_middle(model_text(r), MODEL_RESULT_LIMIT)[0], "isError": r["isError"]})
    return out


#: The share of the context window that triggers a summary.
SUMMARISE_AT = 0.7
#: The share the history is cut down to, so that the next turn does not summarise again at once.
SUMMARISE_TO = 0.5


def estimate_tokens(chars: int) -> int:
    """The tokens of a text, estimated (four characters a token)."""
    return math.ceil(chars / 4)


def _json_len(value: Any) -> int:
    return len(json.dumps(value, separators=(",", ":"), ensure_ascii=False))


def _size_of(part: dict[str, Any]) -> int:
    if part["kind"] == "tool-call":
        return len(part["name"]) + _json_len(part.get("args") or {})
    # An image or a file counts by what it is sent as; a flat figure keeps the estimate stable
    if part["kind"] in ("image", "file"):
        return 4000
    return len(part["text"])


def _chars_of(m: dict[str, Any]) -> int:
    """The characters of one stored message as the model call carries it."""
    if m["role"] == "tool":
        return min(len(model_text(m["result"])) if m.get("result") else 0, MODEL_RESULT_LIMIT) + 16
    return sum(_size_of(p) for p in m["parts"]) + 16


def _transcript(messages: Sequence[dict[str, Any]], summary: Optional[str]) -> str:
    """The text of the messages the summary is made from."""
    lines: list[str] = []
    if summary:
        lines.append(f"Summary so far:\n{summary}")
    for m in messages:
        if m["role"] == "tool":
            r = m.get("result") or {}
            lines.append(f"Tool result ({r.get('callId', '?')}){' [error]' if r.get('isError') else ''}: {truncate_middle(r.get('text', ''), 2000)[0]}")
            continue
        who = "Person" if m["role"] == "user" else "Assistant"
        bits = []
        for p in m["parts"]:
            if p["kind"] == "text":
                bits.append(p["text"])
            elif p["kind"] == "tool-call":
                bits.append(f"[called {p['name']} {truncate_middle(_json_len_text(p.get('args') or {}), 500)[0]}]")
            elif p["kind"] == "image":
                bits.append(f"[an image: {p['mediaType']}]")
            elif p["kind"] == "file":
                bits.append(f"[a file: {p['name']}]")
        lines.append(f"{who}: {' '.join(b for b in bits if b)}")
    return "\n".join(lines)


def _json_len_text(value: Any) -> str:
    return json.dumps(value, separators=(",", ":"), ensure_ascii=False)


def _with_summary(messages: list[dict[str, Any]], summary: str) -> list[dict[str, Any]]:
    """The first message of a request that carries a summary: the summary in front of what the person wrote (a user message, so roles keep alternating)."""
    note = {"kind": "text", "text": f"[Summary of the earlier part of this conversation]\n{summary}\n[End of the summary]"}
    if messages and messages[0]["role"] == "user":
        return [{"role": "user", "parts": [note, *messages[0]["parts"]]}, *messages[1:]]
    return [{"role": "user", "parts": [note]}, *messages]


async def fit_history(*, messages: Sequence[dict[str, Any]], context_window: float, summarise: Callable[[str], Awaitable[str]], summary: Optional[str] = None,
                      summary_up_to: Optional[int] = None, provider_type: Optional[str] = None, overhead_tokens: int = 0, force: bool = False) -> dict[str, Any]:
    """What goes to the model: ``{ messages, summary?, summaryUpTo? }`` (the history after the summary, and the summary and the index it covers, changed or not)."""
    covered = summary_up_to if summary is not None and summary_up_to is not None else -1
    live = [m for m in messages if m["index"] > covered]

    def keeps(sm: Optional[str], rest: Sequence[dict[str, Any]]) -> dict[str, Any]:
        out = to_model_messages(rest, provider_type)
        result: dict[str, Any] = {"messages": _with_summary(out, sm) if sm else out}
        if sm is not None:
            result["summary"] = sm
            if covered >= 0:
                result["summaryUpTo"] = covered
        return result

    summary_chars = len(summary or "")

    def total(rest: Sequence[dict[str, Any]]) -> float:
        return estimate_tokens(summary_chars + sum(_chars_of(m) for m in rest)) + overhead_tokens

    limit = context_window * SUMMARISE_AT
    if not force and total(live) <= limit:
        return keeps(summary, live)
    # The turn boundaries: the positions in ``live`` where a user message starts (not the first)
    starts = [at for at, m in enumerate(live) if m["role"] == "user" and at > 0]
    # Cut the oldest turns until what is left is small enough; the newest turn always stays.  A forced cut (the provider said the request is too long)
    # goes to at most half of what there is, even where it is under the usual target
    target = min(context_window * SUMMARISE_TO, total(live) / 2) if force else context_window * SUMMARISE_TO
    cut = -1
    for at in starts:
        cut = at
        if total(live[at:]) <= target:
            break
    if cut <= 0:
        return keeps(summary, live)
    gone, kept = live[:cut], live[cut:]
    new_summary = (await summarise(_transcript(gone, summary))).strip()
    if not new_summary:
        return keeps(summary, live)
    return {"messages": _with_summary(to_model_messages(kept, provider_type), new_summary), "summary": new_summary, "summaryUpTo": gone[-1]["index"]}
