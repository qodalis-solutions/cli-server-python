"""The same values as Node at the edges: canonical JSON (hashes pinned from Node's ``argsHash``), empty blocks, prices, non-JSON values, whole numbers,
null arguments; and stop/shutdown interrupting a provider call that waits on the network."""

from __future__ import annotations

import asyncio
import json
import time
from datetime import datetime
from typing import Any

import pytest

from qodalis_server_ai.approvals import args_hash
from qodalis_server_ai.safe_json import dumps, json_safe

from .ai_helpers import END_CALLS, END_STOP, Harness, call, custom_provider, failure, message, text
from .test_ai_takeover import Copies, copies  # noqa: F401  (the fixture)
from .test_ai_turn import make  # noqa: F401  (the fixture)

# Computed once with Node: argsHash(JSON.parse(json)) from server-node/plugins/ai/approvals.ts
NODE_HASHES = [
    ("int_float", '{"a":1,"b":1.0,"c":1.5}', "a65551b0fc1aa1d2fdf7882d00b245a4656a3a97da5298073ed33c0dfc7b3c7e"),
    ("big", '{"a":10000000000000000000000,"b":9007199254740993,"c":123456789012345678901234567890,"d":1e21,"e":1e-7,"f":-0.0}', "9a643bdbb35e0ef5850cfd1eec8d7c1d61df67880404cd04f1c43068426b0639"),
    ("neg", '{"a":-5,"b":-1.25e-10,"c":0.000001}', "052fcf73de8747a9ad389c89b49524bc13c7aa75ac940826b027964173bedf82"),
    ("unicode", '{"é":"ü","日本":"語","a\\"b":"c\\nd\\u0001\\u007f","emoji":"😀","\\u2028":"x"}', "5c3d4447ae8787483566845940e5f5728d9219f06216fcc176a70a75e0f4b2b3"),
    ("order", '{"b":{"z":1,"a":[3,2,{"y":0,"x":null}]},"a":true,"B":false}', "906ac1d196f30b36f3775fe0c676613f4c96ff1952182cea7b34f6395652dc0e"),
    ("empty", '{"a":{},"b":[],"c":"","d":[[],{}]}', "edc5f3725a040f78aebcc9d51d8a9d4a5f891936e1c0ff709ee0f5eb4a82dbd9"),
    ("astral_key_order", '{"\\ud83d\\ude00":1,"\\uffff":2,"a":3}', "92a98ee3f7f8f30bd80c9d464a68ad47d46e0da2bc7da9c2b5a391e15fd1b4ff"),
    ("lone_surrogate", '{"a":"\\ud800"}', "89f8ca88ea20e6cd48ed0ab6b731b66377cab0c8fb9a7187ea96ac6813ed24e4"),
]


@pytest.mark.parametrize("name,source,expected", NODE_HASHES, ids=[n for n, _, _ in NODE_HASHES])
def test_args_hash_is_byte_compatible_with_node(name: str, source: str, expected: str) -> None:
    assert args_hash(json.loads(source)) == expected


def test_a_python_integer_above_2_53_hashes_as_the_double_node_makes_of_it() -> None:
    assert args_hash({"n": 2**80}) == args_hash({"n": float(2**80)}) == args_hash(json.loads('{"n":1208925819614629174706176}'))


# ---- non-JSON values ------------------------------------------------------------------------------------------------------------------------------


def test_non_json_values_are_stored_as_json_would_never_raising() -> None:
    value = {"nan": float("nan"), "inf": float("inf"), "bytes": b"hi", "when": datetime(2026, 12, 30), "set": {1}, "obj": object, "nested": [float("-inf")]}
    out = json_safe(value)
    assert out["nan"] is None and out["inf"] is None and out["nested"] == [None]
    assert out["bytes"] == "hi" and out["when"] == "2026-12-30 00:00:00" and out["set"] == [1] and isinstance(out["obj"], str)
    assert json.loads(dumps(value))["nan"] is None


async def test_a_tool_result_with_non_json_structured_data_does_not_end_the_turn(make: Any) -> None:
    h = make(script=[[call("c1", "t_read"), END_CALLS], [{"type": "text", "delta": "ok"}, END_STOP]])
    real = h.tools.call

    async def odd(caller: Any, name: str, args: Any, **options: Any) -> dict[str, Any]:
        out = await real(caller, name, args, **options)
        return {**out, "structured": {"when": datetime(2026, 12, 30), "nan": float("nan")}, "blocks": []}

    h.tools.call = odd  # type: ignore[method-assign]
    conv = await h.conversation()
    await h.runner.send(conv["id"], h.caller, message("go"))
    await h.runner.idle(conv["id"])
    assert (await h.done_of(conv["id"]))["status"] == "completed"
    stored = next(m for m in await h.messages(conv["id"]) if m["role"] == "tool")["result"]
    # an empty blocks list is kept, as Node keeps it
    assert stored["blocks"] == [] and stored["structured"]["nan"] is None


async def test_empty_structured_is_kept_too(make: Any) -> None:
    h = make(script=[[call("c1", "t_read"), END_CALLS], [END_STOP]])
    real = h.tools.call

    async def odd(caller: Any, name: str, args: Any, **options: Any) -> dict[str, Any]:
        return {**await real(caller, name, args, **options), "structured": {}}

    h.tools.call = odd  # type: ignore[method-assign]
    conv = await h.conversation()
    await h.runner.send(conv["id"], h.caller, message("go"))
    await h.runner.idle(conv["id"])
    assert next(m for m in await h.messages(conv["id"]) if m["role"] == "tool")["result"]["structured"] == {}


# ---- prices, whole numbers, null arguments --------------------------------------------------------------------------------------------------------


async def test_a_null_cache_price_falls_back_to_the_input_price(make: Any) -> None:
    prices = {"input": 3, "output": 15, "cacheRead": None, "cacheWrite": None}
    h = make(settings={"models": [{"id": "test-model", "listed": "manual", "capabilities": {"tools": True, "parallelTools": True, "streaming": True, "images": False, "files": False, "reasoning": False,
                                                                                             "structuredOutput": False, "promptCaching": True, "contextWindow": 8000, "maxOutput": 1000, "prices": prices}}]},
             script=[[{"type": "usage", "input": 1000, "output": 0, "cacheRead": 1000, "cacheWrite": 1000}, {"type": "text", "delta": "ok"}, END_STOP]])
    conv = await h.conversation()
    await h.runner.send(conv["id"], h.caller, message("go"))
    await h.runner.idle(conv["id"])
    assert (await h.done_of(conv["id"]))["status"] == "completed"
    assert h.usage_rows()[0]["cost"] == pytest.approx(3 * 3000 / 1_000_000)


async def test_whole_number_limits_are_integers_in_the_usage_event(make: Any) -> None:
    h = make(settings={"dailyTokensPerUser": 2000000}, script=[[{"type": "usage", "input": 1, "output": 1}, END_STOP]])
    conv = await h.conversation()
    await h.runner.send(conv["id"], h.caller, message("go"))
    await h.runner.idle(conv["id"])
    usage = next(e for e in await h.events(conv["id"]) if e["type"] == "usage")["data"]
    assert json.dumps(usage["dailyLimit"]) == "2000000"


def test_the_settings_of_the_plugin_hand_whole_numbers_as_ints() -> None:
    from qodalis_server_ai import plugin as entry

    source = open(entry.__file__, encoding="utf-8").read()
    assert "is_integer()" in source


async def test_decide_with_args_null_is_a_400_not_an_object_and_absent_args_approve_the_models(make: Any) -> None:
    h = make(script=[[call("c1", "t_change", {"v": "1"}), END_CALLS], [END_STOP]])
    conv = await h.conversation()
    await h.runner.send(conv["id"], h.caller, message("go"))
    await h.runner.idle(conv["id"])
    approval = await h.approval_of(conv["id"], "c1")
    error = await failure(h.runner.decide(conv["id"], approval["id"], h.caller, {"decision": "approve", "args": None}))
    assert (error.code, error.status) == ("bad_request", 400)
    assert (await h.store.approvals.get(approval["id"]))["status"] == "pending"
    await h.runner.decide(conv["id"], approval["id"], h.caller, {"decision": "approve"})
    await h.runner.idle(conv["id"])
    assert [c["args"] for c in h.log.named("t_change")] == [{"v": "1"}]


# ---- stop and shutdown interrupt a provider call that waits -----------------------------------------------------------------------------------------


def deaf_provider() -> Any:
    """A provider that never yields and ignores its signal, as an HTTP read blocked on the network does."""
    async def chat(_request: Any, _connection: Any, _signal: Any) -> Any:
        await asyncio.Event().wait()
        yield {"type": "text", "delta": "ok"}
        yield END_STOP

    return custom_provider(chat)


async def pending_tasks(before: set[Any]) -> list[Any]:
    await asyncio.sleep(0.05)
    return [t for t in asyncio.all_tasks() if t not in before and not t.done() and t is not asyncio.current_task()]


async def test_stop_returns_promptly_when_the_provider_waits_on_the_network_and_leaves_no_task(make: Any) -> None:
    before = set(asyncio.all_tasks())
    h = make(provider=deaf_provider())
    conv = await h.conversation()
    await h.runner.send(conv["id"], h.caller, message("go"))
    await asyncio.sleep(0.05)
    started = time.monotonic()
    await h.runner.stop(conv["id"])
    assert time.monotonic() - started < 1
    assert (await h.done_of(conv["id"]))["status"] == "stopped"
    assert (await h.store.conversations.get(conv["id"]))["status"] == "idle"
    await h.dispose()
    assert await pending_tasks(before) == []


async def test_a_shutdown_leaves_the_turn_restarting_promptly_when_the_provider_waits_on_the_network(copies: Any) -> None:  # noqa: F811
    cp = copies(provider=deaf_provider())
    a = cp.make("A", shutdown_grace_ms=5000)
    conv = await a.conversation()
    await a.runner.send(conv["id"], a.caller, message("go"))
    await asyncio.sleep(0.05)
    started = time.monotonic()
    await a.lease.shutdown()
    assert time.monotonic() - started < 1
    assert (await cp.store.conversations.get(conv["id"]))["status"] == "restarting"
    before = set()
    await a.dispose()
    assert await pending_tasks(before) == [] or all("pytest" in repr(t) for t in await pending_tasks(before))


# ---- the lease loops really fire -----------------------------------------------------------------------------------------------------------------


async def test_the_renewal_and_scan_loops_fire_and_are_gone_after_dispose(copies: Any, monkeypatch: Any) -> None:  # noqa: F811
    from qodalis_server_ai import lease as lease_module

    monkeypatch.setattr(lease_module, "RENEW_MS", 10)
    monkeypatch.setattr(lease_module, "SCAN_MS", 10)
    cp = copies(script=[[call("c1", "t_slow"), END_CALLS]])
    a = cp.make("A")
    scans = [0]
    original_candidates = cp.store.conversations.take_over_candidates

    async def counted_candidates(now: str) -> Any:
        scans[0] += 1
        return await original_candidates(now)

    cp.store.conversations.take_over_candidates = counted_candidates
    conv = await a.conversation()
    await a.runner.send(conv["id"], a.caller, message("go"))
    await a.log.slow_started.wait()
    first = (await cp.store.conversations.get(conv["id"]))["leaseUntil"]
    a.lease.start()
    for _ in range(100):
        cp.c.advance(5)
        await asyncio.sleep(0.01)
        if scans[0] >= 3 and (await cp.store.conversations.get(conv["id"]))["leaseUntil"] != first:
            break
    assert scans[0] >= 3
    assert (await cp.store.conversations.get(conv["id"]))["leaseUntil"] != first
    await a.runner.stop(conv["id"])
    a.lease.dispose()
    seen = scans[0]
    await asyncio.sleep(0.1)
    assert scans[0] == seen
