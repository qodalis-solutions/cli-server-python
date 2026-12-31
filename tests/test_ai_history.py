"""History fitting (spec 4.7) and the title of a conversation (4.3 step 6): the pure step, then the turn that uses it, and the instructions vectors.
Ported from Node ``ai-history.test.ts`` and the ``instructions`` vectors of ``ai-rules.test.ts``."""

from __future__ import annotations

import json
import os
from typing import Any

import pytest

from qodalis_server_ai.history import fit_history, to_model_messages
from qodalis_server_ai.instructions import build_instructions
from qodalis_server_ai.model import AiProviderError
from .ai_helpers import END_STOP, Harness, text

VECTORS = json.load(open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures", "2026-12-30-ai-assistant-vectors.json"), encoding="utf-8"))
AT = "2026-01-01T00:00:00.000Z"


def caps(**over: Any) -> dict[str, Any]:
    return {"tools": True, "parallelTools": True, "streaming": True, "images": False, "files": False, "reasoning": False, "structuredOutput": False, "promptCaching": False, "contextWindow": 1000, "maxOutput": 100, **over}


SMALL_WINDOW = {"models": [{"id": "test-model", "capabilities": caps(), "listed": "manual"}]}
_index = [0]


def _next() -> int:
    _index[0] += 1
    return _index[0] - 1


def user(t: str) -> dict[str, Any]:
    i = _next()
    return {"id": f"m{i}", "conversationId": "c", "index": i, "role": "user", "parts": [{"kind": "text", "text": t}], "createdAt": AT}


def assistant(t: str, calls: list[tuple[str, str]] | None = None) -> dict[str, Any]:
    i = _next()
    return {"id": f"m{i}", "conversationId": "c", "index": i, "role": "assistant", "createdAt": AT,
            "parts": [{"kind": "text", "text": t}, *[{"kind": "tool-call", "callId": c, "name": n, "args": {}} for c, n in (calls or [])]]}


def result(call_id: str, t: str) -> dict[str, Any]:
    i = _next()
    return {"id": f"m{i}", "conversationId": "c", "index": i, "role": "tool", "parts": [], "result": {"callId": call_id, "text": t, "isError": False, "truncated": False}, "createdAt": AT}


def long(n: int, c: str = "x") -> str:
    return c * (n * 4)


def conversation() -> list[dict[str, Any]]:
    """Four turns of about 300 tokens each; the second has a tool call and its result."""
    _index[0] = 0
    return [user(long(100, "a")), assistant(long(200, "A")),
            user(long(50, "b")), assistant(long(50, "B"), [("k1", "t_read")]), result("k1", long(100, "R")), assistant(long(100, "C")),
            user(long(100, "c")), assistant(long(200, "D")),
            user(long(100, "d")), assistant(long(200, "E"))]


async def test_under_70_percent_of_the_window_the_messages_pass_unchanged_and_nothing_is_summarised() -> None:
    called = []

    async def summarise(_t: str) -> str:
        called.append(1)
        return "S"

    out = await fit_history(messages=conversation(), context_window=10_000, summarise=summarise)
    assert called == [] and "summary" not in out and "summaryUpTo" not in out
    assert [m["role"] for m in out["messages"]] == ["user", "assistant", "user", "assistant", "tool", "assistant", "user", "assistant", "user", "assistant"]


async def test_over_it_the_oldest_whole_turns_become_one_summary_message_and_a_tool_call_is_never_parted_from_its_result() -> None:
    messages = conversation()
    seen: list[str] = []

    async def summarise(t: str) -> str:
        seen.append(t)
        return "THE SUMMARY"

    out = await fit_history(messages=messages, context_window=1000, summarise=summarise)
    assert len(seen) == 1 and out["summary"] == "THE SUMMARY"
    assert out["summaryUpTo"] >= 1 and messages[out["summaryUpTo"] + 1]["role"] == "user"
    kept = [m for m in messages if m["index"] > out["summaryUpTo"]]
    assert len(out["messages"]) == len(kept)
    first = out["messages"][0]
    assert first["role"] == "user" and "THE SUMMARY" in first["parts"][0]["text"]
    assert "aaaa" in seen[0] and "dddd" not in seen[0]
    call_ids = sorted(p["callId"] for m in out["messages"] if m["role"] == "assistant" for p in m["parts"] if p["kind"] == "tool-call")
    result_ids = sorted(m["callId"] for m in out["messages"] if m["role"] == "tool")
    assert call_ids == result_ids
    assert out["messages"][-1]["role"] == "assistant"


@pytest.mark.parametrize("window", [700, 900, 1200, 1500])
async def test_a_tool_call_turn_is_summarised_whole_or_kept_whole_whichever_cut_is_chosen(window: int) -> None:
    async def summarise(_t: str) -> str:
        return "S"

    out = await fit_history(messages=conversation(), context_window=window, summarise=summarise)
    calls = [p for m in out["messages"] if m["role"] == "assistant" for p in m["parts"] if p["kind"] == "tool-call"]
    assert len(calls) == len([m for m in out["messages"] if m["role"] == "tool"])


async def test_an_earlier_summary_stays_in_front_when_under_the_limit_and_is_summarised_again_with_the_new_turns_when_over() -> None:
    messages = conversation()

    async def never(_t: str) -> str:
        return "never"

    quiet = await fit_history(messages=messages, summary="EARLIER", summary_up_to=5, context_window=100_000, summarise=never)
    assert quiet["summary"] == "EARLIER" and quiet["summaryUpTo"] == 5 and len(quiet["messages"]) == 4
    assert "EARLIER" in quiet["messages"][0]["parts"][0]["text"]
    transcript: list[str] = []

    async def later(t: str) -> str:
        transcript.append(t)
        return "LATER"

    loud = await fit_history(messages=messages, summary="EARLIER", summary_up_to=1, context_window=600, summarise=later)
    assert "EARLIER" in transcript[0] and loud["summary"] == "LATER" and loud["summaryUpTo"] > 1


async def test_a_single_huge_turn_cannot_be_cut_nothing_is_summarised() -> None:
    _index[0] = 0
    one = [user(long(2000)), assistant(long(10))]
    called = []

    async def summarise(_t: str) -> str:
        called.append(1)
        return "S"

    out = await fit_history(messages=one, context_window=1000, summarise=summarise)
    assert called == [] and len(out["messages"]) == 2


async def _history(h: Harness, conversation_id: str) -> None:
    for m in conversation():
        await h.store.messages.append({**m, "conversationId": conversation_id})


async def test_over_70_percent_a_summary_made_with_the_small_model_replaces_the_oldest_turns_for_the_request_and_is_stored() -> None:
    h = Harness(settings=SMALL_WINDOW, completion=True, script=[[text("THE SUMMARY"), {"type": "usage", "input": 5, "output": 5}, END_STOP], [text("answer"), END_STOP]])
    conv = await h.conversation(title="Named already")
    await _history(h, conv["id"])
    await h.runner.send(conv["id"], h.caller, {"text": "next"})
    await h.runner.idle(conv["id"])
    assert len(h.provider.requests) == 2
    assert "THE SUMMARY" in h.provider.requests[1]["messages"][0]["parts"][0]["text"]
    stored = await h.store.conversations.get(conv["id"])
    assert stored["summary"] == "THE SUMMARY" and stored["summaryUpTo"] >= 1
    assert len(await h.messages(conv["id"])) == 10 + 2
    assert "summary" in [r["purpose"] for r in h.usage_rows()]
    await h.dispose()


async def test_context_too_long_from_the_provider_triggers_the_same_step_once_and_a_second_one_ends_the_turn_with_that_code() -> None:
    too_long = AiProviderError("context_too_long", "too long")
    h = Harness(completion=True, script=[too_long, [text("A SUMMARY"), END_STOP], [text("fine"), END_STOP]])
    conv = await h.conversation()
    await _history(h, conv["id"])
    await h.runner.send(conv["id"], h.caller, {"text": "next"})
    await h.runner.idle(conv["id"])
    assert await h.done_of(conv["id"]) == {"status": "completed"}
    assert (await h.store.conversations.get(conv["id"]))["summary"] == "A SUMMARY"
    await h.dispose()
    twice = Harness(completion=True, script=[too_long, [text("S"), END_STOP], too_long])
    conv2 = await twice.conversation()
    await _history(twice, conv2["id"])
    await twice.runner.send(conv2["id"], twice.caller, {"text": "next"})
    await twice.runner.idle(conv2["id"])
    done = await twice.done_of(conv2["id"])
    assert done["status"] == "error" and done["code"] == "context_too_long" and len(twice.provider.requests) == 3
    await twice.dispose()


async def test_the_first_completed_turn_makes_a_title_with_the_small_model_and_later_turns_make_none() -> None:
    h = Harness(completion=True, settings={"smallModel": "test-model"},
                script=[[text("Sure, here is how."), END_STOP], [text('"Cleaning old flows"'), {"type": "usage", "input": 3, "output": 2}, END_STOP], [text("more"), END_STOP]])
    conv = await h.conversation()
    await h.runner.send(conv["id"], h.caller, {"text": "how do I clean up old flows?"})
    await h.runner.idle(conv["id"])
    events = await h.events(conv["id"])
    assert next(e for e in events if e["type"] == "title")["data"] == {"title": "Cleaning old flows"}
    assert (await h.store.conversations.get(conv["id"]))["title"] == "Cleaning old flows"
    assert any(r["purpose"] == "title" and r["userId"] == "u1" for r in h.usage_rows())
    await h.runner.send(conv["id"], h.caller, {"text": "and again"})
    await h.runner.idle(conv["id"])
    assert len([e for e in await h.events(conv["id"]) if e["type"] == "title"]) == 1 and len(h.provider.requests) == 3
    await h.dispose()


async def test_a_title_that_cannot_be_made_leaves_the_turn_completed_and_the_conversation_untitled() -> None:
    down = AiProviderError("unavailable", "down")
    h = Harness(completion=True, script=[[text("ok"), END_STOP], down, down, down])
    conv = await h.conversation()
    await h.runner.send(conv["id"], h.caller, {"text": "hi"})
    await h.runner.idle(conv["id"])
    assert await h.done_of(conv["id"]) == {"status": "completed"}
    assert (await h.store.conversations.get(conv["id"]))["title"] == ""
    await h.dispose()


@pytest.mark.parametrize("case", VECTORS["instructions"]["cases"], ids=lambda c: c["name"])
def test_instructions_vectors(case: dict[str, Any]) -> None:
    assert build_instructions(case["input"]) == case["text"]


def test_the_three_stable_paragraphs_do_not_depend_on_the_person_or_the_page() -> None:
    a, b = VECTORS["instructions"]["cases"][:2]
    assert a["text"].split("\n\n")[:3] == b["text"].split("\n\n")[:3]


def _with_result(text: str, structured: Any = None) -> dict[str, Any]:
    m = result("c1", text)
    m["result"] = {"callId": "c1", "text": text, **({"structured": structured} if structured is not None else {}), "isError": False, "truncated": False}
    return m


def _sent(m: dict[str, Any]) -> str:
    return to_model_messages([m])[0]["text"]


def test_structured_data_printed_with_indentation_goes_compact_and_the_stored_message_is_unchanged() -> None:
    data = {"items": [{"id": 1, "name": "a"}], "total": 1}
    stored = _with_result(json.dumps(data, indent=2), data)
    assert _sent(stored) == '{"items":[{"id":1,"name":"a"}],"total":1}'
    assert "\n" in stored["result"]["text"]


def test_a_json_text_with_a_line_break_after_the_first_bracket_goes_compact_without_structured_data() -> None:
    assert _sent(_with_result("[\n  1,\n  2\n]")) == "[1,2]"
    assert _sent(_with_result('{\n  "a": 1\n}')) == '{"a":1}'


def test_other_texts_text_that_differs_from_the_structured_data_and_invalid_json_are_unchanged() -> None:
    assert _sent(_with_result("plain text")) == "plain text"
    assert _sent(_with_result("[1, 2]")) == "[1, 2]"
    assert _sent(_with_result("Found 1 item", {"a": 1})) == "Found 1 item"
    assert _sent(_with_result("{\n  broken")) == "{\n  broken"
