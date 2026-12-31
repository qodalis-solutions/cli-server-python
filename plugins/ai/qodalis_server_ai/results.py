"""Tool results and the closing of calls: what is stored for a call, what the person and the model get of it (spec 4.3)."""
from __future__ import annotations

import json
import re
import uuid
from typing import Any, Callable, Optional, Union

from qodalis_server_abstractions.secrets import redact_secret_values

from .safe_json import dumps as safe_dumps
from .safe_json import dumps_pretty
from .truncate import truncate_middle

#: The characters of a tool result the model gets, the bytes kept in the stored message, and the characters in a ``tool-result`` event.
MODEL_RESULT_LIMIT = 20_000
STORED_RESULT_LIMIT = 1024 * 1024
EVENT_RESULT_LIMIT = 4000
#: The most the blocks of a result may weigh (JSON text) in an event.
EVENT_BLOCKS_LIMIT = 16 * 1024


_PRETTY_START = re.compile(r"^[{\[]\r?\n")


def model_text(result: dict[str, Any]) -> str:
    """The text of a stored result as the model gets it, before the cut: JSON the renderers printed with indentation goes compact (the stored text and
    what the Console shows stay as they are).  Structured data whose pretty-printed form is the text, or a text that parses as JSON and starts with ``{``
    or ``[`` and a line break, is written without spaces; any other text is unchanged."""
    text, structured = result["text"], result.get("structured")
    try:
        if structured is not None:
            return safe_dumps(structured) if dumps_pretty(structured) == text else text
        if _PRETTY_START.match(text):
            return safe_dumps(json.loads(text))
    except (ValueError, TypeError, RecursionError):
        return text
    return text


def is_plain_object(v: Any) -> bool:
    return isinstance(v, dict)


def _bytes(text: str) -> int:
    return len(text.encode("utf-8", errors="replace"))


def cut_to_bytes(text: str, limit: int) -> tuple[str, bool]:
    """The text cut in the middle to at most ``limit`` bytes of UTF-8."""
    if _bytes(text) <= limit:
        return text, False
    chars = limit
    cut = truncate_middle(text, chars)[0]
    # Multi-byte characters weigh more than one unit: shrink the room until the bytes fit
    for _ in range(20):
        size = _bytes(cut)
        if size <= limit:
            break
        chars = max(1, (chars * limit) // size - 8)
        cut = truncate_middle(text, chars)[0]
    return cut, True


def redact_deep(value: Any) -> Any:
    """The value with every registered secret masked in its strings (deep)."""
    if isinstance(value, str):
        return redact_secret_values(value)
    if isinstance(value, list):
        return [redact_deep(v) for v in value]
    if isinstance(value, dict):
        return {k: redact_deep(v) for k, v in value.items()}
    return value


def _canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def restore_masked(edited: Any, original: Any) -> Any:
    """The arguments the person sent back, with every value that is exactly the redacted form of the original value at the same path put back to the
    original (the approval view showed the mask, and posting it back must not run the tool with the mask).  What the person really changed stays."""
    if _canonical(redact_deep(original)) == _canonical(edited):
        return original
    if isinstance(edited, list) and isinstance(original, list):
        return [restore_masked(v, original[i]) if i < len(original) else v for i, v in enumerate(edited)]
    if isinstance(edited, dict) and isinstance(original, dict):
        return {k: restore_masked(v, original[k]) if k in original else v for k, v in edited.items()}
    return edited


def compact(value: Any) -> str:
    return safe_dumps(value)


async def store_result(runner: Any, run: Any, call_id: str, raw: dict[str, Any]) -> None:
    """Masks the secrets of a result, applies the limits, stores it as a ``tool`` message and announces it."""
    # Another copy owns the conversation now: a turn that lost it writes nothing
    if await runner.not_ours(run):
        return
    truncated = False
    blocks_text = compact(redact_deep(raw["blocks"])) if raw.get("blocks") is not None else None
    structured_text = compact(redact_deep(raw["structured"])) if raw.get("structured") is not None else None
    redacted = redact_secret_values(raw["text"])

    def size() -> int:
        return _bytes(redacted) + _bytes(blocks_text or "") + _bytes(structured_text or "")

    # The stored result as a whole (text, blocks, structured) is at most 1 MiB of UTF-8: structured and blocks go first, then the text is cut
    if size() > STORED_RESULT_LIMIT and structured_text is not None:
        structured_text, truncated = None, True
    if size() > STORED_RESULT_LIMIT and blocks_text is not None:
        blocks_text, truncated = None, True
    text, text_cut = cut_to_bytes(redacted, STORED_RESULT_LIMIT)
    truncated = truncated or text_cut
    result: dict[str, Any] = {"callId": call_id, "text": text, **({"blocks": json.loads(blocks_text)} if blocks_text is not None else {}),
                              **({"structured": json.loads(structured_text)} if structured_text is not None else {}), "isError": raw["isError"], "truncated": truncated}
    await runner.deps.store.messages.append({"id": str(uuid.uuid4()), "conversationId": run.conversation_id, "role": "tool", "parts": [], "result": result, "createdAt": runner.stamp()})
    short, short_cut = truncate_middle(result["text"], EVENT_RESULT_LIMIT)
    event_blocks = blocks_text is not None and len(blocks_text) <= EVENT_BLOCKS_LIMIT
    await runner.emit(run.conversation_id, "tool-result", {
        "callId": call_id, "isError": raw["isError"], "text": short, **({"blocks": result["blocks"]} if event_blocks else {}),
        "truncated": truncated or short_cut or (blocks_text is not None and not event_blocks),
    })


async def close_open_calls(runner: Any, conversation_id: str, text: Union[str, Callable[[Optional[dict[str, Any]]], str]], *,
                           keep: Optional[Callable[[Optional[dict[str, Any]]], bool]] = None, expire_approved: bool = False) -> None:
    """Gives every call that has no result an error result (a turn that ends leaves none open: the next request would be invalid).  ``text`` may depend
    on the approval of the call; ``keep`` leaves the calls it is true for open (pending approvals wait for the person); ``expire_approved`` ends the
    approvals of the calls it closed that were approved (the call never ran, so the decision no longer stands)."""
    store = runner.deps.store
    stored = await store.messages.all(conversation_id)
    answered = {m["result"]["callId"] for m in stored if m["role"] == "tool" and m.get("result")}
    approvals = await store.approvals.list(conversation_id)
    approved: list[str] = []
    for message in stored:
        if message["role"] != "assistant":
            continue
        for part in message["parts"]:
            if part["kind"] != "tool-call" or part["callId"] in answered:
                continue
            approval = next((a for a in approvals if a["callId"] == part["callId"]), None)
            if keep is not None and keep(approval):
                continue
            answered.add(part["callId"])
            said = text(approval) if callable(text) else text
            result = {"callId": part["callId"], "text": said, "isError": True, "truncated": False}
            await store.messages.append({"id": str(uuid.uuid4()), "conversationId": conversation_id, "role": "tool", "parts": [], "result": result, "createdAt": runner.stamp()})
            await runner.emit(conversation_id, "tool-result", {"callId": part["callId"], "isError": True, "text": said, "truncated": False})
            if approval is not None and approval["status"] == "approved":
                approved.append(part["callId"])
    if expire_approved and approved:
        await store.approvals.expire_approved(conversation_id, approved)
        for a in approvals:
            if a["callId"] in approved:
                await runner.emit(conversation_id, "approval-decided", {"approvalId": a["id"], "status": "expired"})
