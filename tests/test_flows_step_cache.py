"""The step result cache and the ``cache.invalidate`` step (contract 35.6, vectors 35.8): key derivation, what is stored, validation."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest

from qodalis_cli.cache import CliCache, CliCachePluginService
from qodalis_cli_flows.steps.cache_invalidate import create_cache_invalidate_step
from qodalis_cli_flows.steps.registry import BuiltInStepDeps, FlowStepRegistry, register_built_in_steps
from qodalis_cli_flows.steps.step_cache_key import StepCacheKey
from qodalis_cli_flows.steps.step_cache import canonical_json, step_cache_entry_key, step_cache_request, step_cache_tag, with_step_cache
from qodalis_cli_flows.validate import FlowValidationContext, validate_definition
from qodalis_cli_server_abstractions import CliCaller, FlowContext, FlowStepContext, FlowStepError, FlowStepPort
from qodalis_cli_server_abstractions.cache import CACHE_MISS, MemoryCacheStore

VECTORS = json.loads((Path(__file__).parent / "fixtures" / "2026-12-26-cache-one-mechanism-vectors.json").read_text(encoding="utf-8"))
STEP_CACHE = VECTORS["stepCache"]
INVALIDATE = VECTORS["cacheInvalidate"]


def expand(value: Any) -> Any:
    """``{"$repeat": {text, count}}`` in a vector stands for the text repeated."""
    if isinstance(value, list):
        return [expand(v) for v in value]
    if isinstance(value, dict):
        if "$repeat" in value:
            return str(value["$repeat"]["text"]) * value["$repeat"]["count"]
        return {k: expand(v) for k, v in value.items()}
    return value


@pytest.mark.parametrize("k", STEP_CACHE["keys"], ids=lambda k: f"{k['flowId']} v{k['version']} {k['nodeId']} {k['key']!r} {k['kind']} {json.dumps(k['config'], ensure_ascii=False)}")
def test_the_key_of_a_cached_step_result(k):
    request = step_cache_request(k["kind"], k["config"])
    assert request == k["request"]
    assert hashlib.sha256(request.encode("utf-8")).hexdigest() == k["requestDigest"]
    assert step_cache_entry_key(k["flowId"], k["version"], k["nodeId"], k["key"], request, base64.b64decode(k["secret"], validate=True)) == k["entryKey"]
    assert k["entryKey"].endswith(f":{k['hash']}")
    assert step_cache_tag(k["flowId"]) == k["tag"]


def test_canonical_json_keys_sorted_by_their_utf_8_bytes_recursively_no_whitespace_array_order_kept():
    assert canonical_json({"b": 1, "a": {"d": [3, {"y": 1, "x": 2}], "c": None}}) == '{"a":{"c":null,"d":[3,{"x":2,"y":1}]},"b":1}'
    # U+FF5E sorts before U+1F600 by code point (UTF-8), though not by UTF-16 code units
    assert canonical_json({"\U0001F600": 1, "\uFF5E": 2}) == '{"\uFF5E":2,"\U0001F600":1}'


def test_canonical_json_writes_strings_and_numbers_as_javascript_json_stringify_does():
    assert canonical_json("a/b \u2028 \x7f \x01 \x1f \"\\ \b\f\n\r\t é") == '"a/b \u2028 \x7f \\u0001 \\u001f \\"\\\\ \\b\\f\\n\\r\\t é"'
    assert canonical_json([1.0, 1.5, -0.0, 1e21, 1e-7, 123456789012345680000.0, 0.000001, 2 ** 53 + 1, 5, True, False, None, float("nan")]) == (
        "[1,1.5,0,1e+21,1e-7,123456789012345680000,0.000001,9007199254740992,5,true,false,null,null]"
    )
    assert canonical_json("\ud800") == '"\\ud800"'


class Clock:
    def __init__(self) -> None:
        self.now = 1_800_000_000_000.0

    def __call__(self) -> float:
        return self.now


def rig():
    clock = Clock()
    cache = CliCache(MemoryCacheStore(now=clock), now=clock)
    service = CliCachePluginService(cache)
    return cache, service, service.namespace("flows.steps"), clock


def key_of(service) -> StepCacheKey:
    """The holder of the step cache's key over the cache service, as the flows plugin builds it."""
    return StepCacheKey(lambda: service.namespace("flows.steps-key", private=True))


class Logger:
    def __init__(self) -> None:
        self.warnings: list[str] = []

    def warning(self, message: str, *args: Any) -> None:
        self.warnings.append(message % args if args else message)

    def debug(self, *a: Any) -> None: ...
    def info(self, *a: Any) -> None: ...
    def error(self, *a: Any) -> None: ...


def ctx(config: dict, flow_id: str, node_id: str, debug: bool = False, version: int = 1) -> FlowStepContext:
    return FlowStepContext(
        config=config, context=FlowContext(trigger={"kind": "manual", "input": {}, "data": {}}, steps={}, vars={}, run={"id": "r"}, flow={"id": flow_id, "name": "x", "version": version}),
        idempotency_key="r:n:1", cancellation_event=asyncio.Event(), caller=CliCaller(user_id="flow:x", user_name="flow:x", permissions=[]), logger=Logger(),
        now=lambda: datetime.now(timezone.utc), flow={"id": flow_id, "name": "x", "version": version}, run_id="r", node_id=node_id, debug=debug)


@pytest.mark.parametrize("case", STEP_CACHE["behaviour"], ids=lambda c: c["name"])
async def test_what_a_step_stores_and_when_it_answers_from_the_cache(case):
    _, service, steps, clock = rig()
    stepkey = key_of(service)
    state = {"executed": 0, "next": {}}

    async def execute(_ctx):
        state["executed"] += 1
        if state["next"].get("error"):
            raise FlowStepError(state["next"]["error"]["code"], "failed")
        return FlowStepPort(port="out", output=expand(state["next"]["output"]))

    for call in case["calls"]:
        if call["op"] == "advance":
            clock.now += call["seconds"] * 1000
        elif call["op"] == "invalidateFlow":
            await steps.delete_by_tag(step_cache_tag(call["flowId"]))
        elif call["op"] == "together":
            # ``count`` calls start at once (each execution takes about 20 ms); the n-th execution gets results[min(n, len-1)]
            executions = {"n": 0}

            async def slow(_ctx, call=call, executions=executions):
                result = call["results"][min(executions["n"], len(call["results"]) - 1)]
                executions["n"] += 1
                await asyncio.sleep(0.02)
                if result.get("error"):
                    raise FlowStepError(result["error"], "failed")
                return FlowStepPort(port="out", output=expand(result["output"]))

            keys = call.get("keys") or [call["key"]]
            wrapped = with_step_cache(slow, lambda: steps, call.get("kind", "http"), stepkey.get)
            outcomes = await asyncio.gather(*[
                wrapped(ctx({"cache": {"key": keys[i % len(keys)], "ttlSeconds": call["ttlSeconds"]}}, call["flowId"], call["nodeId"], False, call.get("version", 1)))
                for i in range(call["count"])
            ], return_exceptions=True)
            assert executions["n"] == call["expect"]["executed"], f"{case['name']}: executed"
            assert len([o for o in outcomes if isinstance(o, FlowStepPort) and isinstance(o.output, dict) and o.output.get("cached") is True]) == call["expect"]["cached"], f"{case['name']}: cached"
            assert len([o for o in outcomes if isinstance(o, BaseException)]) == call["expect"]["failed"], f"{case['name']}: failed"
        else:
            state["next"] = call["result"]
            before = state["executed"]
            try:
                wrapped = with_step_cache(execute, lambda: steps, call.get("kind", "http"), stepkey.get)
                result = await wrapped(ctx({**call.get("config", {}), "cache": {"key": call["key"], "ttlSeconds": call["ttlSeconds"]}}, call["flowId"], call["nodeId"], call.get("debug") is True, call.get("version", 1)))
            except FlowStepError:
                assert call["expect"]["executed"] is True
                continue
            assert (state["executed"] - before == 1) is call["expect"]["executed"], f"{case['name']}: executed"
            assert (isinstance(result.output, dict) and result.output.get("cached") is True) is call["expect"]["cached"], f"{case['name']}: cached"
            assert result.port == "out"
            if call["expect"]["cached"]:
                assert result.output["status"] == 200


async def test_without_a_cache_service_the_step_simply_runs_a_cache_that_fails_does_not_fail_the_step():
    state = {"runs": 0}

    async def execute(_ctx):
        state["runs"] += 1
        return FlowStepPort(port="out", output={"n": state["runs"]})

    config = {"cache": {"key": "k", "ttlSeconds": 10}}
    assert (await with_step_cache(execute, lambda: None, "http", key_of(rig()[1]).get)(ctx(config, "f", "n"))).output == {"n": 1}

    class Broken:
        async def get(self, key):
            raise RuntimeError("down")

        async def set(self, key, value, options=None):
            raise RuntimeError("down")

        async def get_or_create(self, key, factory, options=None):
            raise RuntimeError("down")

    wrapped = with_step_cache(execute, lambda: Broken(), "http", key_of(rig()[1]).get)
    c = ctx(config, "f", "n")
    assert (await wrapped(c)).output == {"n": 2}
    assert len(c.logger.warnings) == 1
    # a step without the option is untouched
    assert (await wrapped(ctx({}, "f", "n"))).output == {"n": 3}


def make_registry() -> FlowStepRegistry:
    registry = FlowStepRegistry()
    register_built_in_steps(registry)
    return registry


REGISTRY = make_registry()


def issues_of(c: dict) -> list[tuple]:
    definition = {
        "schema": 1,
        "nodes": [{"id": "trigger", "type": "trigger.manual", "config": {}}, {"id": "step", "type": c["type"], "config": expand(c["config"])}, {"id": "done", "type": "control.end", "config": {}}],
        "edges": [{"id": "e1", "from": "trigger", "to": "step", "port": "out"}, {"id": "e2", "from": "step", "to": "done", "port": "out"}],
        "permissions": c.get("permissions") or [],
    }
    context = FlowValidationContext(has_permission=lambda _n: True, cache_namespaces=c.get("cacheNamespaces") or [])
    return sorted((i["code"], i.get("field") or "") for i in validate_definition(definition, REGISTRY, context) if i.get("nodeId") == "step" and i.get("severity", "error") == "error")


CASES = [("step cache", c) for c in STEP_CACHE["validation"]] + [("cache.invalidate", c) for c in INVALIDATE["validation"]]


@pytest.mark.parametrize("group,case", CASES, ids=[f"{g}: {c['name']}" for g, c in CASES])
def test_validation_vector(group, case):
    assert issues_of(case) == sorted((i["code"], i["field"]) for i in case["issues"])


def invalidate(config: dict, namespaces: list | None = None):
    cache, service, steps, _ = rig()
    step = create_cache_invalidate_step(lambda: service, lambda: namespaces or [])
    return cache, service, steps, (lambda: step(ctx(config, "f1", "n")))


async def test_cache_invalidate_deletes_by_tag_and_by_key_in_the_namespace_and_answers_how_many():
    from qodalis_cli_server_abstractions.cache import CliCacheOptions

    _, _, steps, go = invalidate({"namespace": "flows.steps", "tags": ["flow:f1"], "keys": ["f2:n:x"]})
    await steps.set("f1:n:a", 1, CliCacheOptions(tags=["flow:f1"]))
    await steps.set("f1:n:b", 2, CliCacheOptions(tags=["flow:f1"]))
    await steps.set("f2:n:x", 3)
    await steps.set("f3:n:y", 4)
    result = await go()
    assert result.port == "out" and result.output == {"namespace": "flows.steps", "deleted": 3}
    assert await steps.get("f3:n:y") == 4
    from qodalis_cli_server_abstractions.cache import CACHE_MISS

    assert await steps.get("f1:n:a") is CACHE_MISS


async def test_cache_invalidate_refuses_a_namespace_that_is_not_flows_steps_or_in_the_option_even_when_the_definition_predates_it():
    _, _, _, go = invalidate({"namespace": "content", "tags": ["a"]})
    with pytest.raises(FlowStepError) as err:
        await go()
    assert err.value.code == "namespace_not_allowed"
    _, _, _, allowed = invalidate({"namespace": "content", "tags": ["a"]}, ["content"])
    assert (await allowed()).port == "out"


def test_cache_invalidate_is_unavailable_without_a_cache_service():
    registry = FlowStepRegistry()
    register_built_in_steps(registry, deps=BuiltInStepDeps(step_cache=lambda: None, cache_service=lambda: None, cache_namespaces=lambda: []))
    assert registry.is_available("cache.invalidate") is False
    with_cache = FlowStepRegistry()
    register_built_in_steps(with_cache, deps=BuiltInStepDeps(step_cache=lambda: None, cache_service=lambda: object(), cache_namespaces=lambda: []))
    assert with_cache.is_available("cache.invalidate") is True


async def test_an_output_with_a_lone_surrogate_succeeds_and_is_simply_not_cached():
    """Review 8, finding 4: a parsed response body with ``"\\ud800"`` made the size check raise after the call had succeeded."""
    _, service, steps, _ = rig()
    runs = {"n": 0}

    async def execute(_ctx):
        runs["n"] += 1
        return FlowStepPort(port="out", output={"status": 200, "body": json.loads('"\\ud800"')})

    wrapped = with_step_cache(execute, lambda: steps, "http", key_of(service).get)
    c = ctx({"cache": {"key": "k", "ttlSeconds": 10}}, "f", "n")
    result = await wrapped(c)
    assert result.port == "out" and result.output["body"] == "\ud800"
    assert c.logger.warnings == []
    # not kept: the next call runs again
    assert (await wrapped(ctx({"cache": {"key": "k", "ttlSeconds": 10}}, "f", "n"))).output.get("cached") is None
    assert runs["n"] == 2


CONFIG = {"url": "https://rates.example/eur", "cache": {"key": "EUR", "ttlSeconds": 600}}


def counted():
    state = {"runs": 0}

    async def execute(_ctx):
        state["runs"] += 1
        return FlowStepPort(port="out", output={"status": 200, "n": state["runs"]})

    return state, execute


async def test_the_entry_key_carries_a_hex_hmac_not_the_sha256_of_the_old_scheme():
    _, service, steps, _ = rig()
    holder = key_of(service)
    _, execute = counted()
    await with_step_cache(execute, lambda: steps, "http", holder.get)(ctx(CONFIG, "f1", "get"))
    secret = await holder.get()
    expected = step_cache_entry_key("f1", 1, "get", "EUR", step_cache_request("http", CONFIG), secret)
    assert (await steps.get(expected))["n"] == 1
    old = "f1:1:get:" + hashlib.sha256(("EUR\u0000" + hashlib.sha256(step_cache_request("http", CONFIG).encode()).hexdigest()).encode()).hexdigest()
    assert expected != old
    assert await steps.get(old) is CACHE_MISS


async def test_a_lost_key_entry_makes_a_new_key_and_the_old_results_are_never_hit_they_expire_by_their_ttl():
    _, service, steps, clock = rig()
    holder = key_of(service)
    state, execute = counted()
    wrapped = with_step_cache(execute, lambda: steps, "http", holder.get)
    assert "cached" not in (await wrapped(ctx(CONFIG, "f1", "get"))).output
    assert (await wrapped(ctx(CONFIG, "f1", "get"))).output["cached"] is True
    old_key = await holder.get()
    # the entry is lost (a clear everywhere, an eviction) and the event that says so reaches the process
    assert await service.namespace("flows.steps-key").delete("key") is True
    holder.invalidated({"origin": "b", "namespace": "flows.steps-key", "keys": ["flows.steps-key:key"]})
    assert "cached" not in (await wrapped(ctx(CONFIG, "f1", "get"))).output
    assert state["runs"] == 2
    new_key = await holder.get()
    assert new_key != old_key
    # the old result is still stored, under the old key's name, and nothing reads it
    old_name = step_cache_entry_key("f1", 1, "get", "EUR", step_cache_request("http", CONFIG), old_key)
    assert (await steps.get(old_name))["n"] == 1
    again = (await wrapped(ctx(CONFIG, "f1", "get"))).output
    assert again["n"] == 2 and again["cached"] is True
    clock.now += 601_000
    assert await steps.get(old_name) is CACHE_MISS


async def test_a_key_that_cannot_be_had_never_fails_the_step_and_never_reaches_the_log_the_step_runs_uncached():
    state, execute = counted()

    async def down():
        raise RuntimeError("the cache is down")

    wrapped = with_step_cache(execute, lambda: object(), "http", down)
    c = ctx(CONFIG, "f1", "get")
    assert (await wrapped(c)).output["n"] == 1
    assert (await wrapped(c)).output["n"] == 2
    assert len(c.logger.warnings) == 2
    assert "the cache is down" in "\n".join(c.logger.warnings)
    assert state["runs"] == 2


async def test_without_a_key_function_the_option_is_ignored():
    _, _, steps, _ = rig()
    state, execute = counted()
    wrapped = with_step_cache(execute, lambda: steps)
    await wrapped(ctx(CONFIG, "f1", "get"))
    assert (await wrapped(ctx(CONFIG, "f1", "get"))).output["n"] == 2
    assert state["runs"] == 2
