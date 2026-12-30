"""The registry of model providers: matching, the models cache and manual models.  Ported from Node ``ai-providers.test.ts``."""

from __future__ import annotations

import pytest

from qodalis_server_abstractions import QdResolvedConnection
from qodalis_server_ai.providers import AiProviders
from qodalis_server_ai.testing import scripted_provider


def connection(type_: str = "ai-test", name: str = "main") -> QdResolvedConnection:
    return QdResolvedConnection(name=name, type=type_, kind="ai", settings={})


def caps(**over: object) -> dict:
    return {"tools": True, "parallelTools": True, "streaming": True, "images": True, "files": True, "reasoning": True, "structuredOutput": True, "promptCaching": True, "contextWindow": 1000, "maxOutput": 100, **over}


def test_finds_the_provider_of_a_connection_by_its_connection_type() -> None:
    providers = AiProviders()
    p = scripted_provider([])
    providers.register(p)
    assert providers.for_connection(connection("ai-test")) is p
    assert providers.for_connection(connection("ai-other")) is None


def test_refuses_a_second_provider_for_one_connection_type() -> None:
    providers = AiProviders()
    providers.register(scripted_provider([]))
    with pytest.raises(ValueError, match="ai-test"):
        providers.register(scripted_provider([]))


async def test_a_manual_model_with_the_same_id_replaces_the_provider_one() -> None:
    providers = AiProviders()
    providers.register(scripted_provider([]))
    manual = [{"id": "test-model", "title": "Mine", "capabilities": caps(tools=False), "listed": "manual"}, {"id": "extra", "capabilities": caps(), "listed": "manual"}]
    listed = await providers.models(connection(), manual)
    assert [[m["id"], m["listed"]] for m in listed] == [["test-model", "manual"], ["extra", "manual"]]
    assert listed[0]["capabilities"]["tools"] is False
    assert [[m["id"], m["listed"]] for m in await providers.models(connection(), [])] == [["test-model", "table"]]


async def test_asks_the_provider_once_within_ten_minutes_again_after_them_and_after_invalidate() -> None:
    now = [1_000_000]
    providers = AiProviders(now=lambda: now[0])
    p = scripted_provider([])
    calls = [0]
    inner = p.models

    async def counted(c):  # noqa: ANN001
        calls[0] += 1
        return await inner(c)

    p.models = counted
    providers.register(p)
    await providers.models(connection(), [])
    now[0] += 9 * 60_000
    await providers.models(connection(), [])
    assert calls[0] == 1
    assert [m["id"] for m in await providers.models(connection(), [{"id": "m2", "capabilities": caps(), "listed": "manual"}])] == ["test-model", "m2"]
    assert calls[0] == 1
    now[0] += 2 * 60_000
    await providers.models(connection(), [])
    assert calls[0] == 2
    providers.invalidate()
    await providers.models(connection(), [])
    assert calls[0] == 3
    await providers.models(connection("ai-test", "second"), [])
    assert calls[0] == 4


async def test_answers_nothing_for_a_connection_without_a_provider() -> None:
    assert await AiProviders().models(connection("ai-none"), []) == []
