"""One call per cached step (contract 40): concurrent first runs of one key make one upstream call and the others read the stored result, through
``get_or_create`` with the store's lock; a failed call is not stored and the next waiter calls; the wait is bounded by the step's timeout; with the
store unavailable the step calls without the lock.  Memory store here; two caches over one real Redis (``QCLI_TEST_REDIS``) at the end."""

from __future__ import annotations

import asyncio
import functools
import json
import os
import random
import string
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Iterator, Optional

import pytest

from qodalis_cli.cache import CliCache, CliCachePluginService
from qodalis_cli_flows.steps.step_cache import with_step_cache
from qodalis_cli_flows.steps.step_cache_key import StepCacheKey
from qodalis_cli_server_abstractions import CliCaller, FlowContext, FlowStepContext, FlowStepError, FlowStepPort, guarded_fetch
from qodalis_cli_server_abstractions.cache import MemoryCacheStore

from .flows_api_helpers import Rig, rig


class Upstream:
    """An upstream that answers ``/rate/<code>`` after ``delay`` seconds and fails the first ``fail_first`` calls."""

    def __init__(self, delay: float = 0.6, fail_first: int = 0) -> None:
        self.delay, self.fail_first, self.calls = delay, fail_first, 0
        self.lock = threading.Lock()
        upstream = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802
                with upstream.lock:
                    upstream.calls += 1
                    n = upstream.calls
                time.sleep(upstream.delay)
                body = json.dumps({"path": self.path, "n": n}).encode()
                self.send_response(500 if n <= upstream.fail_first else 200)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *a: Any) -> None: ...

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.port = self.server.server_address[1]

    def stop(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(5)


class T:
    def __init__(self, r: Rig, upstream: Upstream) -> None:
        self.r, self.upstream = r, upstream

    @property
    def calls(self) -> int:
        return self.upstream.calls

    def publish(self, timeout: Optional[str] = None) -> None:
        node = {"id": "get", "type": "action.http", "config": {"url": f"http://127.0.0.1:{self.upstream.port}/rate/{{{{ trigger.input.code }}}}", "cache": {"key": "{{ trigger.input.code }}", "ttlSeconds": 60}}}
        if timeout:
            node["policy"] = {"timeout": timeout}
        definition = {
            "schema": 1, "permissions": ["http:request"],
            "nodes": [{"id": "trigger", "type": "trigger.manual", "config": {}}, node, {"id": "done", "type": "control.end", "config": {"output": "{{ steps.get.output }}"}}],
            "edges": [{"id": "e1", "from": "trigger", "to": "get", "port": "out"}, {"id": "e2", "from": "get", "to": "done", "port": "out"}],
        }
        assert self.r.api("post", "", body={"name": "rates", "definition": definition}).status_code == 201
        assert self.r.api("post", "/rates/publish", body={}).status_code < 300

    def start(self, code: str, **extra: Any) -> str:
        return self.r.api("post", "/rates/run", body={"input": {"code": code}, **extra}).json()["runId"]

    def finished(self, run_id: str) -> dict:
        for _ in range(400):
            run = self.r.api("get", f"/runs/{run_id}").json()
            if run["status"] in ("completed", "failed", "cancelled", "timed_out"):
                return run
            time.sleep(0.025)
        raise AssertionError("the run did not finish")


@contextmanager
def target(delay: float = 0.6, fail_first: int = 0, store: Any = None) -> Iterator[T]:
    upstream = Upstream(delay, fail_first)
    local = functools.partial(guarded_fetch, allow_private=True)
    try:
        with rig(configure=lambda b: b.set_http_client(local).set_settings(lambda: {"cacheNamespaces": []})) as r:
            if store is not None:
                async def install() -> None:  # a store is made and installed inside the server's event loop
                    r.cli.cache.use_store(store())

                r.client.portal.call(install)
            yield T(r, upstream)
    finally:
        upstream.stop()


def test_30_concurrent_first_runs_of_one_key_call_upstream_once_the_other_29_answer_the_stored_result_with_cached_true():
    with target() as t:
        t.publish()
        ids = [t.start("EUR") for _ in range(30)]
        runs = [t.finished(i) for i in ids]
        assert [r["status"] for r in runs] == ["completed"] * 30
        assert t.calls == 1
        assert len([r for r in runs if r["output"].get("cached") is True]) == 29
        assert all(r["output"]["body"]["n"] == 1 for r in runs)
        # other keys do not wait for this one: two keys, two calls
        for run_id in [t.start("SEK"), t.start("SEK"), t.start("NOK")]:
            t.finished(run_id)
        assert t.calls == 3


def test_a_failed_call_is_not_stored_the_next_waiter_calls_and_the_ones_after_it_read_its_result():
    with target(fail_first=1) as t:
        t.publish()
        runs = [t.finished(i) for i in [t.start("EUR") for _ in range(4)]]
        assert len([r for r in runs if r["status"] == "failed"]) == 1
        assert len([r for r in runs if r["status"] == "completed"]) == 3
        # call 1 failed, call 2 (the next waiter) succeeded and was stored, the other two read it
        assert t.calls == 2
        assert len([r for r in runs if r["status"] == "completed" and r["output"].get("cached") is True]) == 2


def test_a_debug_run_reads_the_cache_but_neither_takes_the_lock_nor_stores():
    with target(delay=0.05) as t:
        t.publish()
        debug = t.finished(t.start("EUR", debug=True))
        assert debug["status"] == "completed" and t.calls == 1
        assert "cached" not in t.finished(t.start("EUR"))["output"]
        assert t.calls == 2


class HeldElsewhere(MemoryCacheStore):
    """A shared store whose lock is always held by someone else, and whose entry never appears: the waiting copy."""

    shared = True

    def __init__(self) -> None:
        super().__init__()
        self.lock_calls = 0

    async def lock(self, key: str, ms: float) -> None:
        self.lock_calls += 1
        return None


def test_a_lock_held_by_another_copy_is_waited_for_at_most_the_steps_timeout_and_the_run_never_hangs():
    made: list = []
    with target(delay=0.05, store=lambda: made.append(HeldElsewhere()) or made[0]) as t:
        t.publish(timeout="1s")
        started = time.monotonic()
        run = t.finished(t.start("EUR"))
        assert time.monotonic() - started < 5
        assert run["status"] in ("failed", "completed", "timed_out")
        assert made[0].lock_calls > 1


class Down(MemoryCacheStore):
    name = "down"
    shared = True

    async def get(self, key):  # noqa: ANN001
        raise ConnectionError("Command timed out")

    async def set(self, key, entry):  # noqa: ANN001
        raise ConnectionError("Command timed out")

    async def lock(self, key, ms):  # noqa: ANN001
        raise ConnectionError("Command timed out")

    async def ping(self) -> None:
        raise ConnectionError("Command timed out")


def test_with_the_store_unavailable_the_step_calls_without_the_lock_once_per_run_and_the_runs_complete():
    with target(delay=0.02, store=Down) as t:
        t.publish()
        for i in (1, 2, 3):
            run = t.finished(t.start("EUR"))
            assert run["status"] == "completed" and "cached" not in run["output"]
            assert t.calls == i
        # Together: this process's single flight still makes about one call for the three
        runs = [t.finished(i) for i in [t.start("SEK"), t.start("SEK"), t.start("SEK")]]
        assert [r["status"] for r in runs] == ["completed"] * 3
        assert t.calls <= 6


# ------------------------------------------------------------------ the wrapper on its own


def step_ctx(timeout_ms: int = 5000, key: str = "k") -> FlowStepContext:
    class Logger:
        def __getattr__(self, name: str) -> Any:
            return lambda *a, **k: None

    return FlowStepContext(
        config={"cache": {"key": key, "ttlSeconds": 60}}, context=FlowContext(trigger={"kind": "manual", "input": {}, "data": {}}, steps={}, vars={}, run={"id": "r"}, flow={"id": "f1", "name": "x", "version": 1}),
        idempotency_key="r:n:1", cancellation_event=asyncio.Event(), caller=CliCaller(user_id="flow:x", user_name="flow:x", permissions=[]), logger=Logger(),
        now=lambda: datetime.now(timezone.utc), flow={"id": "f1", "name": "x", "version": 1}, run_id="r", node_id="n", timeout_ms=timeout_ms)


def wrapper_rig(store: Any):
    cache = CliCache(store)
    service = CliCachePluginService(cache)
    steps = service.namespace("flows.steps")
    holder = StepCacheKey(lambda: service.namespace("flows.steps-key", private=True))
    return cache, steps, holder.get


async def test_a_result_that_must_not_be_stored_is_returned_as_it_is_and_concurrent_callers_each_call():
    _, steps, key = wrapper_rig(MemoryCacheStore())
    calls = {"n": 0}

    async def execute(_ctx):
        calls["n"] += 1
        await asyncio.sleep(0.03)
        return FlowStepPort(port="out", output=None)

    wrapped = with_step_cache(execute, lambda: steps, "http", key)
    results = await asyncio.gather(wrapped(step_ctx()), wrapped(step_ctx()), wrapped(step_ctx()))
    assert all(r.port == "out" and r.output is None for r in results)
    assert calls["n"] == 3


async def test_the_error_of_a_failed_call_keeps_its_code_for_the_caller_that_made_it():
    _, steps, key = wrapper_rig(MemoryCacheStore())

    async def execute(_ctx):
        raise FlowStepError("upstream_down", "down")

    with pytest.raises(FlowStepError) as info:
        await with_step_cache(execute, lambda: steps, "http", key)(step_ctx())
    assert info.value.code == "upstream_down"


async def test_a_cache_that_fails_after_the_call_succeeded_returns_the_result_and_runs_no_second_call():
    class Unstorable(MemoryCacheStore):
        async def write(self, key, entry):  # noqa: ANN001, ANN201
            raise RuntimeError("cannot keep it")

        async def set(self, key, entry):  # noqa: ANN001
            raise RuntimeError("cannot keep it")

    _, steps, key = wrapper_rig(Unstorable())
    calls = {"n": 0}

    async def execute(_ctx):
        calls["n"] += 1
        return FlowStepPort(port="out", output={"n": calls["n"]})

    result = await with_step_cache(execute, lambda: steps, "http", key)(step_ctx())
    assert result.output == {"n": 1} and calls["n"] == 1


# ------------------------------------------------------------------ two caches on one Redis

REDIS = os.environ.get("QCLI_TEST_REDIS")


@pytest.mark.skipif(not REDIS, reason="QCLI_TEST_REDIS is not set")
async def test_15_concurrent_first_runs_on_each_of_two_caches_over_one_redis_call_upstream_once_a_failed_call_is_not_stored_and_the_next_waiter_calls():
    import redis.asyncio as aioredis

    from qodalis_cli_cache_redis import RedisCacheStore

    prefix = "qcli:test:onecall:" + "".join(random.choices(string.ascii_lowercase + string.digits, k=8)) + ":"
    stores = []

    def copy():
        store = RedisCacheStore(url=REDIS, key_prefix=prefix)
        stores.append(store)
        _, steps, key = wrapper_rig(store)
        return lambda: steps, key

    try:
        a, b = copy(), copy()
        calls = {"n": 0}

        async def execute(_ctx):
            calls["n"] += 1
            n = calls["n"]
            await asyncio.sleep(0.3)
            return FlowStepPort(port="out", output={"n": n})

        results = await asyncio.gather(*[with_step_cache(execute, a[0], "http", a[1])(step_ctx()) for _ in range(15)], *[with_step_cache(execute, b[0], "http", b[1])(step_ctx()) for _ in range(15)])
        assert calls["n"] == 1
        assert len([r for r in results if r.output.get("cached") is True]) == 29
        assert all(r.output["n"] == 1 for r in results)

        # a failing first call: one caller fails, the next waiter calls; the rest read its result
        calls2 = {"n": 0}

        async def flaky(_ctx):
            calls2["n"] += 1
            n = calls2["n"]
            await asyncio.sleep(0.2)
            if n == 1:
                raise FlowStepError("down", "down")
            return FlowStepPort(port="out", output={"n": n})

        outcomes = await asyncio.gather(
            *[with_step_cache(flaky, a[0], "http", a[1])(step_ctx(key="other")) for _ in range(6)],
            *[with_step_cache(flaky, b[0], "http", b[1])(step_ctx(key="other")) for _ in range(6)],
            return_exceptions=True,
        )
        assert len([o for o in outcomes if isinstance(o, BaseException)]) == 1
        assert calls2["n"] == 2
    finally:
        for store in stores:
            await store.stop()
        r = aioredis.from_url(REDIS)
        keys = await r.keys(f"{prefix}*")
        if keys:
            await r.delete(*keys)
        await r.aclose()
