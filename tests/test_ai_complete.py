"""The service ``ai`` for other plugins (spec 4.4): ``complete`` and ``capabilities``.  Ported from Node ``ai-complete.test.ts`` and the vectors ``capabilities``."""

from __future__ import annotations

import json
import os
from typing import Any

from qodalis_server_abstractions import QdCaller, QdResolvedConnection

from qodalis_server_ai.completion import UNKNOWN_CAPABILITIES, AiCompletion
from qodalis_server_ai.errors import AiError
from qodalis_server_ai.memory_store import MemoryAiStore
from qodalis_server_ai.model import AiCapabilityError
from qodalis_server_ai.providers import AiProviders
from .ai_helpers import END_STOP, Harness, text

ROOT = os.path.dirname(os.path.abspath(__file__))
VECTORS = json.load(open(os.path.join(ROOT, "fixtures", "2026-12-30-ai-assistant-vectors.json"), encoding="utf-8"))


def usage(i: int, o: int) -> dict[str, Any]:
    return {"type": "usage", "input": i, "output": o}


def caps(**over: Any) -> dict[str, Any]:
    return {"tools": True, "parallelTools": True, "streaming": True, "images": False, "files": False, "reasoning": False, "structuredOutput": False, "promptCaching": False, "contextWindow": 100000, "maxOutput": 4000, **over}


ANN = {"userId": "ann-id", "userName": "ann", "permissions": ["ai:use"]}
SCHEMA = {"type": "object", "properties": {"n": {"type": "number"}}, "required": ["n"]}
PLAIN = {"models": [{"id": "test-model", "capabilities": caps(), "listed": "manual"}]}


async def test_returns_the_text_and_the_usage_and_writes_a_usage_row_with_the_purpose() -> None:
    h = Harness(completion=True, script=[[text("Hel"), text("lo"), usage(10, 4), END_STOP]])
    out = await h.service.complete({"purpose": "tasks.summary", "system": "Be brief", "prompt": "Say hello"}, ANN)
    assert out["text"] == "Hello" and out["usage"] == {"input": 10, "output": 4, "cacheRead": 0, "cacheWrite": 0}
    request = h.provider.requests[0]
    assert request["system"] == "Be brief" and request["tools"] == []
    assert request["messages"] == [{"role": "user", "parts": [{"kind": "text", "text": "Say hello"}]}]
    rows = await h.store.usage.by_day_model("ann-id", "2000-01-01", "2100-01-01")
    assert rows[0]["input"] == 10 and rows[0]["model"] == "test-model"
    assert len([r for r in h.usage_rows() if r["purpose"] == "tasks.summary" and r["userId"] == "ann-id"]) == 1


async def test_a_caller_object_of_the_server_works_as_well_as_a_dict() -> None:
    h = Harness(completion=True, script=[[text("a"), usage(1, 1), END_STOP]])
    await h.service.complete({"purpose": "p", "prompt": "x"}, QdCaller(user_id="ann-id", user_name="ann", permissions=["ai:use"]))
    assert h.usage_rows()[0]["userId"] == "ann-id"


async def test_counts_against_the_budget_of_the_caller_429_budget_user() -> None:
    h = Harness(completion=True, settings={"dailyTokensPerUser": 100}, script=[[text("a"), usage(80, 30), END_STOP], [text("b"), END_STOP]])
    await h.service.complete({"purpose": "p", "prompt": "one"}, ANN)
    try:
        await h.service.complete({"purpose": "p", "prompt": "two"}, ANN)
        raise AssertionError("expected a refusal")
    except AiError as refused:
        assert (refused.code, refused.status) == ("budget_user", 429)
    assert len(h.provider.requests) == 1
    # another person is not blocked by it
    assert (await h.service.complete({"purpose": "p", "prompt": "three"}, {**ANN, "userId": "dan-id", "userName": "dan"}))["text"] == "b"


async def test_with_a_schema_on_a_model_without_structured_output_an_invalid_first_answer_causes_exactly_one_repair_call() -> None:
    h = Harness(completion=True, settings=PLAIN, script=[[text("here you go: nope"), END_STOP], [text('{"n": 7}'), END_STOP]])
    out = await h.service.complete({"purpose": "p", "prompt": "give n", "schema": SCHEMA}, ANN)
    assert out["structured"] == {"n": 7} and len(h.provider.requests) == 2
    first = h.provider.requests[0]
    assert '"required"' in first["system"] and "responseSchema" not in first
    assert "nope" in json.dumps(h.provider.requests[1]["messages"])


async def test_a_valid_first_answer_is_one_call_a_repair_that_is_still_invalid_is_an_error_not_a_third_call() -> None:
    good = Harness(completion=True, settings=PLAIN, script=[[text('{"n": 1}'), END_STOP]])
    assert (await good.service.complete({"purpose": "p", "prompt": "x", "schema": SCHEMA}, ANN))["structured"] == {"n": 1}
    assert len(good.provider.requests) == 1
    bad = Harness(completion=True, settings=PLAIN, script=[[text('{"n": "a"}'), END_STOP], [text('{"n": "b"}'), END_STOP], [text('{"n": 3}'), END_STOP]])
    try:
        await bad.service.complete({"purpose": "p", "prompt": "x", "schema": SCHEMA}, ANN)
        raise AssertionError("expected invalid_output")
    except AiError as failure:
        assert failure.code == "invalid_output"
    assert len(bad.provider.requests) == 2


async def test_with_structured_output_the_schema_goes_to_the_provider_and_there_is_no_repair() -> None:
    h = Harness(completion=True, settings={"models": [{"id": "test-model", "capabilities": caps(structuredOutput=True), "listed": "manual"}]}, script=[[text('{"n": 2}'), END_STOP]])
    out = await h.service.complete({"purpose": "p", "prompt": "x", "schema": SCHEMA}, ANN)
    assert out["structured"] == {"n": 2} and h.provider.requests[0]["responseSchema"] == SCHEMA


async def test_a_request_that_needs_images_on_a_model_without_them_raises_a_capability_error_naming_images_before_any_call() -> None:
    h = Harness(completion=True, settings={"models": [{"id": "test-model", "capabilities": caps(), "listed": "manual"}]})
    try:
        await h.service.complete({"purpose": "p", "prompt": [{"role": "user", "parts": [{"kind": "image", "mediaType": "image/png", "data": "AAAA"}]}]}, ANN)
        raise AssertionError("expected a capability error")
    except AiCapabilityError as failure:
        assert failure.capability == "images" and "images" in str(failure)
    assert h.provider.requests == []


async def test_model_small_uses_the_small_model_setting_else_the_assistant_model() -> None:
    h = Harness(completion=True, settings={"smallModel": "tiny"}, script=[[text("a"), END_STOP], [text("b"), END_STOP]])
    await h.service.complete({"purpose": "p", "prompt": "x", "model": "small"}, ANN)
    await h.service.complete({"purpose": "p", "prompt": "x", "model": "assistant"}, ANN)
    assert [r["model"] for r in h.provider.requests] == ["tiny", "test-model"]


async def test_capabilities_is_the_capabilities_of_the_model_of_the_settings_and_none_when_not_configured() -> None:
    h = Harness(completion=True, settings={"models": [{"id": "test-model", "capabilities": caps(images=True), "listed": "manual"}]})
    c = h.service.capabilities()
    assert c["images"] is True and c["tools"] is True and h.service.capabilities("assistant")["images"] is True
    none = Harness(completion=True, settings={"model": ""})
    assert none.service.capabilities() is None
    try:
        await none.service.complete({"purpose": "p", "prompt": "x"}, ANN)
        raise AssertionError("expected not_configured")
    except AiError as failure:
        assert failure.code == "not_configured"


async def test_a_service_that_is_not_bound_is_not_configured() -> None:
    from qodalis_server_ai.service import AiService

    service = AiService()
    assert service.capabilities() is None
    try:
        await service.complete({"purpose": "p", "prompt": "x"}, ANN)
        raise AssertionError("expected not_configured")
    except AiError as failure:
        assert (failure.code, failure.status) == ("not_configured", 503)


def test_the_unknown_capabilities_are_the_vectors() -> None:
    assert VECTORS["capabilities"]["unknown"] == UNKNOWN_CAPABILITIES


def _case_caps(images: bool) -> dict[str, Any]:
    return {**UNKNOWN_CAPABILITIES, "images": images}


import pytest  # noqa: E402


@pytest.mark.parametrize("case", VECTORS["capabilities"]["cases"], ids=lambda c: c["name"])
def test_capabilities_of_a_model_vectors(case: dict[str, Any]) -> None:
    from qodalis_server_ai.testing import scripted_provider

    connection = QdResolvedConnection(name="main", type="ai-test", kind="ai", settings={})
    providers = AiProviders()
    if case["settings"]["provider"]:
        providers.register(scripted_provider([]))
    # the last list the provider gave
    providers._cache["main"] = (0, [{"id": m["id"], "capabilities": _case_caps(m["images"]), "listed": "api"} for m in case["providerModels"]])
    settings = {"model": case["settings"]["model"], "smallModel": case["settings"]["smallModel"], "models": [{"id": m["id"], "capabilities": _case_caps(m["images"]), "listed": "manual"} for m in case["manual"]]}
    completion = AiCompletion(store=MemoryAiStore(), providers=providers, settings=lambda: settings, connection=lambda: connection if case["settings"]["connection"] else None)
    got = completion.capabilities(case["ask"])
    expected = case["expect"]
    if expected is None:
        assert got is None
    else:
        assert got == (VECTORS["capabilities"]["unknown"] if expected == "unknown" else {**VECTORS["capabilities"]["unknown"], **expected})
