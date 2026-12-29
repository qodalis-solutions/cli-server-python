"""The flow engine and worker (flows-engine.test.ts): durability, checkpoints and counted calls, timing, retries and leases, configs,
errors and sizes, cancel, secrets.  Time is a fake clock with fake timers; nothing sleeps."""

from __future__ import annotations

import asyncio
import json

import pytest

from qodalis_server_flows.clock import parse_iso
from qodalis_server_flows.engine import retry_delay_ms
from qodalis_server_flows.memory_store import MemoryFlowsStore
from qodalis_server_flows.secrets import SecretMasker, create_secret_resolver
from qodalis_server_flows.service import SYSTEM_CALLER, FlowsService
from qodalis_server_flows.store import PageRequest
from qodalis_server_flows.worker import FlowWorker
from qodalis_server_abstractions import FlowStepError, FlowStepPort, FlowStepType

from .flows_helpers import Env, RecordingBus, chain, cmd, flush, hang, iso

CMD = {"permissions": ["commands:execute"]}


def page(size: int = 100) -> PageRequest:
    return PageRequest(1, size, 0)


async def rows_of(e: Env, run_id: str, size: int = 100) -> list[dict]:
    return (await e.raw.list_steps(run_id, page(size)))["items"]


# -- durability ----------------------------------------------------------------------------------------------------------

async def test_a_run_keeps_the_version_it_started_with_after_a_newer_publish():
    e = Env()
    flow = await e.add_flow(chain([("s", "control.set", {"values": {"v": 1}})]))
    run = await e.add_run(flow)
    await e.raw.insert_version({"flowId": flow["id"], "version": 2, "definition": chain([("s", "control.set", {"values": {"v": 2}})]), "note": None, "publishedAt": "2026-12-24T10:00:00.000Z", "publishedBy": None})
    await e.raw.set_flow_state(flow["id"], {"publishedVersion": 2}, "2026-12-24T10:00:01.000Z")
    later = await e.add_run(flow, flowVersion=2)
    assert (await e.run_to_end(run["id"]))["state"]["vars"] == {"v": 1}
    assert (await e.run_to_end(later["id"]))["state"]["vars"] == {"v": 2}


async def test_a_draft_run_executes_its_copy_of_the_draft_and_its_graph_is_dropped_when_it_ends():
    e = Env()
    flow = await e.add_flow(chain([("s", "control.set", {"values": {"v": "published"}})]))
    run = await e.add_run(flow, flowVersion=0, draftDefinition=chain([("s", "control.set", {"values": {"v": "draft"}})]))
    assert (await e.run_to_end(run["id"]))["state"]["vars"] == {"v": "draft"}
    assert e.compiled.peek(f"draft:{run['id']}") is None
    assert e.compiled.size == 0


async def test_resumes_a_run_whose_lease_expired_and_passes_the_same_idempotency_key():
    e = Env()
    keys: list[str] = []
    state = {"first": True}

    async def a(ctx):
        keys.append(ctx.idempotency_key)
        if state["first"]:
            state["first"] = False
            await asyncio.Event().wait()  # the instance "crashes" here
        return FlowStepPort(port="out", output={"text": "ok"})

    e.executors["a"] = a
    flow = await e.add_flow(chain([("a", "action.command", {"command": "echo"}), ("done", "control.end")], **CMD))
    run = await e.add_run(flow)
    claimed = (await e.raw.claim_runs(iso(e.time.ms), 5, "dead", iso(e.time.ms + 60_000), lambda _f: 10))[0]
    abort = asyncio.Event()
    crashed = asyncio.ensure_future(e.engine.advance(claimed, "dead", abort))
    await flush()
    assert (await e.raw.get_run(run["id"]))["status"] == "running"
    e.time.ms += 61_000
    done = await e.run_to_end(run["id"])
    assert done["status"] == "completed"
    assert keys == [f"{run['id']}:a:1", f"{run['id']}:a:1"]
    abort.set()
    crashed.cancel()
    await asyncio.gather(crashed, return_exceptions=True)
    assert [(r["nodeId"], r["status"]) for r in await rows_of(e, run["id"], 50)] == [("a", "completed"), ("done", "completed")]


async def test_a_wait_due_while_the_worker_was_stopped_resumes_on_the_next_tick():
    e = Env()
    flow = await e.add_flow(chain([("w", "control.wait", {"duration": "5m"}), ("done", "control.end", {"output": "{{ steps.w.output.resumedAt }}"})]))
    run = await e.add_run(flow)
    await e.worker.tick()
    await e.time.drive(e.worker.settle())
    waiting = await e.raw.get_run(run["id"])
    assert (waiting["status"], waiting["wakeAt"], waiting["claimToken"], waiting["leaseUntil"]) == ("waiting", "2026-12-24T10:05:00.000Z", None, None)
    e.time.ms += 3_600_000
    await e.worker.tick()
    await e.time.drive(e.worker.settle())
    got = await e.raw.get_run(run["id"])
    assert (got["status"], got["output"]) == ("completed", "2026-12-24T11:00:00.000Z")


async def test_cancel_stops_before_the_next_step_and_writes_no_row_for_it():
    e = Env()
    flow = await e.add_flow(chain([("a", "action.command", {"command": "x"}), ("b", "action.command", {"command": "y"})], **CMD))
    run = await e.add_run(flow)

    async def a(ctx):
        await e.raw.request_cancel(run["id"])
        return FlowStepPort(port="out", output={})

    e.executors["a"] = a
    e.executors["b"] = cmd()
    done = await e.run_to_end(run["id"])
    assert done["status"] == "cancelled"
    assert [r["nodeId"] for r in await rows_of(e, run["id"], 50)] == ["a"]
    assert e.bus.types == ["flow:run-started", "flow:run-cancelled"]


async def test_a_run_cancelled_while_queued_ends_cancelled_without_a_row():
    e = Env()
    flow = await e.add_flow(chain([("s", "control.set", {"values": {"a": 1}})]))
    run = await e.add_run(flow)
    await e.raw.request_cancel(run["id"])
    done = await e.run_to_end(run["id"])
    assert done["status"] == "cancelled"
    assert (await e.raw.list_steps(run["id"], page(5)))["total"] == 0


async def test_a_run_that_was_active_past_max_run_seconds_ends_timed_out_and_is_announced_as_failed():
    e = Env(max_run_seconds=100)

    async def slow(ctx):
        e.time.ms += 200_000
        return FlowStepPort(port="out", output={})

    e.executors["a"] = slow
    flow = await e.add_flow(chain([("a", "action.command", {"command": "x"}), ("s", "control.set", {"values": {"a": 1}})], **CMD))
    run = await e.add_run(flow)
    done = await e.run_to_end(run["id"])
    assert (done["status"], done["error"]["code"], done["error"]["message"]) == ("timed_out", "run_timeout", "the run was active for more than 100 seconds")
    last = e.events[-1]
    assert last["type"] == "flow:run-failed" and last["data"]["status"] == "timed_out" and last["data"]["error"]["code"] == "run_timeout"


async def test_a_wait_does_not_use_up_max_run_seconds():
    e = Env(max_run_seconds=86_400)
    flow = await e.add_flow(chain([("w", "control.wait", {"duration": "3d"}), ("s", "control.set", {"values": {"a": 1}})]))
    done = await e.run_to_end((await e.add_run(flow))["id"])
    assert done["status"] == "completed"
    assert parse_iso(done["completedAt"]) - parse_iso(done["startedAt"]) >= 3 * 86_400_000


async def test_max_run_days_bounds_the_whole_life_waits_included():
    e = Env(max_run_days=30)
    flow = await e.add_flow(chain([("w1", "control.wait", {"duration": "16d"}), ("w2", "control.wait", {"duration": "16d"}), ("s", "control.set", {"values": {"a": 1}})]))
    done = await e.run_to_end((await e.add_run(flow))["id"])
    assert done["status"] == "timed_out" and done["error"]["code"] == "run_timeout" and done["error"]["message"] == "the run is older than 30 days"
    ok = Env(max_run_days=30)
    fine = await ok.add_flow(chain([("w1", "control.wait", {"duration": "14d"}), ("w2", "control.wait", {"duration": "14d"}), ("s", "control.set", {"values": {"a": 1}})]))
    assert (await ok.run_to_end((await ok.add_run(fine))["id"]))["status"] == "completed"


async def test_run_error_is_the_failure_that_led_to_an_error_branch_and_stays_the_last_failure_of_the_run():
    e = Env()

    async def boom(ctx):
        raise FlowStepError("http_status", "the server said 500")

    e.executors["a"] = boom
    definition = {
        "schema": 1,
        "nodes": [{"id": "trigger", "type": "trigger.manual", "config": {}}, {"id": "before", "type": "control.set", "config": {"values": {"seen": "{{ run.error }}"}}},
                  {"id": "a", "type": "action.command", "config": {"command": "x"}},
                  {"id": "alert", "type": "control.set", "config": {"values": {"says": "{{ run.error.step }}: {{ run.error.code }}: {{ run.error.message }}"}}},
                  {"id": "done", "type": "control.end", "config": {"output": {"says": "{{ vars.says }}", "later": "{{ run.error.step }}"}}}],
        "edges": [{"id": "e1", "from": "trigger", "to": "before", "port": "out"}, {"id": "e2", "from": "before", "to": "a", "port": "out"}, {"id": "e3", "from": "a", "to": "alert", "port": "error"},
                  {"id": "e4", "from": "alert", "to": "done", "port": "out"}],
        "permissions": ["commands:execute"],
    }
    done = await e.run_to_end((await e.add_run(await e.add_flow(definition)))["id"])
    assert done["status"] == "completed"
    assert done["output"] == {"says": "a: http_status: the server said 500", "later": "a"}


async def test_step_limit_fails_a_loop_at_max_run_steps():
    e = Env(max_run_steps=1000)
    definition = {
        "schema": 1, "variables": {"n": 0},
        "nodes": [{"id": "trigger", "type": "trigger.manual", "config": {}}, {"id": "a", "type": "control.set", "config": {"values": {"n": "{{ vars.n + 1 }}"}}},
                  {"id": "b", "type": "control.set", "config": {"values": {"m": 1}}}],
        "edges": [{"id": "e1", "from": "trigger", "to": "a", "port": "out"}, {"id": "e2", "from": "a", "to": "b", "port": "out"}, {"id": "e3", "from": "b", "to": "a", "port": "out"}],
    }
    flow = await e.add_flow(definition)
    run = await e.add_run(flow)
    done = await e.run_to_end(run["id"])
    assert (done["status"], done["error"]["code"], done["state"]["stepCount"]) == ("failed", "step_limit", 1000)
    assert (await e.raw.list_steps(run["id"], page(1)))["total"] == 1000
    assert done["error"]["message"] == "a run may enter at most 1000 steps"


async def test_inline_steps_buffered_before_a_crash_are_written_again_on_resume_without_duplicating_rows():
    e = Env()
    flow = await e.add_flow(chain([("s1", "control.set", {"values": {"a": 1}}), ("s2", "control.set", {"values": {"b": 2}}), ("c", "action.command", {"command": "x"}), ("done", "control.end")], **CMD))
    e.executors["c"] = cmd()
    run = await e.add_run(flow)
    real = e.raw.save_run
    state = {"failures": 1}

    async def flaky(*args, **kwargs):
        if state["failures"] > 0:
            state["failures"] -= 1
            raise RuntimeError("database went away")
        return await real(*args, **kwargs)

    e.raw.save_run = flaky  # type: ignore[method-assign]
    claimed = (await e.raw.claim_runs(iso(e.time.ms), 5, "t1", iso(e.time.ms + 60_000), lambda _f: 10))[0]
    with pytest.raises(RuntimeError, match="database went away"):
        await e.engine.advance(claimed, "t1", asyncio.Event())
    assert (await e.raw.get_run(run["id"]))["state"]["stepCount"] == 0
    assert (await e.raw.list_steps(run["id"], page(5)))["total"] == 0
    e.time.ms += 61_000
    done = await e.run_to_end(run["id"])
    assert done["status"] == "completed"
    assert [(r["seq"], r["nodeId"], r["status"]) for r in await rows_of(e, run["id"], 50)] == [(1, "s1", "completed"), (2, "s2", "completed"), (3, "c", "completed"), (4, "done", "completed")]


async def test_a_step_interrupted_after_its_running_row_was_saved_is_run_again_on_the_same_row():
    e = Env()
    flow = await e.add_flow(chain([("s", "control.set", {"values": {"a": 1}}), ("c", "action.command", {"command": "x"}), ("done", "control.end")], **CMD))
    run = await e.add_run(flow)
    state = {"calls": 0}

    async def c(ctx):
        state["calls"] += 1
        if state["calls"] == 1:
            asyncio.ensure_future(e.worker.drain())  # the server stops while the step runs
            return await hang()(ctx)
        return FlowStepPort(port="out", output={"text": "ok"})

    e.executors["c"] = c
    await e.worker.tick()
    await e.time.drive(e.worker.settle())
    got = await e.raw.get_run(run["id"])
    assert (got["status"], got["claimToken"], got["leaseUntil"]) == ("running", None, None)
    assert [(r["nodeId"], r["status"]) for r in await rows_of(e, run["id"], 9)] == [("s", "completed"), ("c", "running")]
    fresh = Env(store=e.raw, executors={"c": c}, start=iso(e.time.ms))
    done = await fresh.run_to_end(run["id"])
    assert done["status"] == "completed"
    assert state["calls"] == 2
    assert [(r["seq"], r["nodeId"], r["status"], r["attempt"]) for r in await rows_of(e, run["id"], 9)] == [(1, "s", "completed", 1), (2, "c", "completed", 1), (3, "done", "completed", 1)]


# -- checkpoints and counted calls ---------------------------------------------------------------------------------------

async def test_a_run_of_trigger_if_set_command_end_makes_three_transactions():
    e = Env()
    definition = {
        "schema": 1,
        "nodes": [{"id": "trigger", "type": "trigger.manual", "config": {}}, {"id": "check", "type": "control.if", "config": {"condition": "true"}},
                  {"id": "set", "type": "control.set", "config": {"values": {"a": 1}}}, {"id": "run", "type": "action.command", "config": {"command": "echo hi"}},
                  {"id": "end", "type": "control.end", "config": {}}],
        "edges": [{"id": "e1", "from": "trigger", "to": "check", "port": "out"}, {"id": "e2", "from": "check", "to": "set", "port": "true"},
                  {"id": "e3", "from": "set", "to": "run", "port": "out"}, {"id": "e4", "from": "run", "to": "end", "port": "out"}],
        "permissions": ["commands:execute"],
    }
    e.executors["run"] = cmd()
    flow = await e.add_flow(definition)
    run = await e.add_run(flow)
    e.calls.clear()
    done = await e.run_to_end(run["id"])
    assert done["status"] == "completed"
    assert e.calls.count("save_run") == 3
    assert [(r["nodeId"], r["status"]) for r in await rows_of(e, run["id"], 9)] == [("check", "completed"), ("set", "completed"), ("run", "completed"), ("end", "completed")]


async def test_a_run_of_only_pure_steps_is_one_transaction():
    e = Env()
    flow = await e.add_flow(chain([("a", "control.set", {"values": {"a": 1}}), ("b", "control.set", {"values": {"b": 2}}), ("done", "control.end")]))
    run = await e.add_run(flow)
    e.calls.clear()
    await e.run_to_end(run["id"])
    assert e.calls.count("save_run") == 1


async def test_a_step_type_declared_inline_runs_in_memory_like_the_control_steps():
    async def pure(ctx):
        return FlowStepPort(port="out", output={"pure": True})

    e = Env(register=lambda r: r.register(FlowStepType(type="demo.pure", title="Pure", group="demo", ports=["out"], config_schema={"type": "object"}, inline=True, execute=pure), "demo"))
    flow = await e.add_flow(chain([("p", "demo.pure"), ("done", "control.end")]))
    run = await e.add_run(flow)
    e.calls.clear()
    done = await e.run_to_end(run["id"])
    assert done["state"]["steps"]["p"] == {"output": {"pure": True}}
    assert e.calls.count("save_run") == 1


async def test_a_claim_tick_with_nothing_due_makes_one_claim_call_and_nothing_else():
    e = Env()
    e.calls.clear()
    assert await e.worker.tick() == 0
    assert e.calls == ["claim_runs"]


async def test_a_compiled_version_is_parsed_once_for_100_runs():
    e = Env(max_parallel_runs=100)
    flow = await e.add_flow(chain([("s", "control.set", {"values": {"a": "{{ trigger.input.n * 2 }}"}}), ("done", "control.end", {"output": "{{ vars.a }}"})], limits={"maxConcurrentRuns": 100}))
    runs = []
    for i in range(100):
        runs.append(await e.add_run(flow, trigger={"kind": "manual", "input": {"n": i}, "data": {"n": i}}))
    for _ in range(40):
        await e.worker.tick()
        await e.time.drive(e.worker.settle())
        if (await e.raw.list_runs(status=["queued", "running"], paging=PageRequest(1, 1, 0)))["total"] == 0:
            break
    assert e.compiled.compiles == 1
    assert (await e.raw.get_run(runs[7]["id"]))["output"] == 14
    assert (await e.raw.list_runs(status="completed", paging=PageRequest(1, 1, 0)))["total"] == 100


# -- timing, retries and leases ------------------------------------------------------------------------------------------

def test_retry_delays_fixed_linear_exponential_at_most_one_hour():
    assert [retry_delay_ms("fixed", 30_000, a) for a in (1, 2, 3)] == [30_000] * 3
    assert [retry_delay_ms("linear", 10_000, a) for a in (1, 2, 3)] == [10_000, 20_000, 30_000]
    assert [retry_delay_ms("exponential", 10_000, a) for a in (1, 2, 3, 4)] == [10_000, 20_000, 40_000, 80_000]
    assert retry_delay_ms("exponential", 3_600_000, 3) == 3_600_000
    assert retry_delay_ms("linear", 1_800_000, 3) == 3_600_000


@pytest.mark.parametrize("strategy,delay,expected", [
    ("fixed", None, [30_000, 30_000, 30_000]), ("linear", "10s", [10_000, 20_000, 30_000]),
    ("exponential", "10s", [10_000, 20_000, 40_000]), ("exponential", "1h", [3_600_000] * 3)])
async def test_the_strategy_waits_between_attempts_asserted_through_wake_at(strategy, delay, expected):
    from datetime import datetime

    e = Env()
    wakes: list[float] = []

    async def a(ctx):
        raise FlowStepError("command_failed", "nope")

    e.executors["a"] = a
    flow = await e.add_flow(chain([("a", "action.command", {"command": "x"})], **CMD))
    flow["draft"]["nodes"][1]["policy"] = {"retries": 3, "retryStrategy": strategy, **({"retryDelay": delay} if delay else {})}
    await e.raw.insert_version({"flowId": flow["id"], "version": 2, "definition": flow["draft"], "note": None, "publishedAt": iso(e.time.ms), "publishedBy": None})
    run = await e.add_run(flow, flowVersion=2)
    for i in range(4):
        await e.worker.tick()
        await e.time.drive(e.worker.settle())
        current = await e.raw.get_run(run["id"])
        if current["status"] != "waiting":
            break
        wake = datetime.fromisoformat(current["wakeAt"].replace("Z", "+00:00")).timestamp() * 1000
        wakes.append(wake - e.time.ms)
        row = (await rows_of(e, run["id"], 5))[0]
        assert (row["status"], row["attempt"]) == ("waiting", i + 1)
        e.time.ms = wake
    assert wakes == expected
    done = await e.raw.get_run(run["id"])
    assert done["status"] == "failed" and done["error"]["code"] == "command_failed" and done["error"]["nodeId"] == "a"
    rows = await rows_of(e, run["id"], 5)
    assert len(rows) == 1 and rows[0]["status"] == "failed" and rows[0]["attempt"] == 4


async def test_a_step_that_outlives_its_timeout_gets_the_abort_signal_and_fails_with_step_timeout():
    e = Env()
    seen = {}

    def a(ctx):
        seen["event"] = ctx.cancellation_event
        return hang()(ctx)

    e.executors["a"] = a
    definition = chain([("a", "action.command", {"command": "x"})], **CMD)
    definition["nodes"][1]["policy"] = {"timeout": "5s"}
    flow = await e.add_flow(definition)
    run = await e.add_run(flow)
    done = await e.run_to_end(run["id"])
    assert seen["event"].is_set()
    assert (done["status"], done["error"]["code"], done["error"]["nodeId"]) == ("failed", "step_timeout", "a")


async def test_the_lease_is_renewed_every_20_seconds_while_a_long_step_runs_and_the_timers_are_cleared_afterwards():
    e = Env()
    gate = asyncio.Event()

    async def a(ctx):
        await gate.wait()
        return FlowStepPort(port="out", output={})

    e.executors["a"] = a
    flow = await e.add_flow(chain([("a", "action.command", {"command": "x"})], **CMD))
    run = await e.add_run(flow)
    await e.worker.tick()
    await flush()
    await flush()
    assert e.calls.count("renew_lease") == 0
    started = e.time.ms
    # The cancel look-out (every 2 seconds) ticks in between: fire timers until the lease was renewed twice
    for _ in range(100):
        if e.calls.count("renew_lease") >= 2:
            break
        e.time.fire_next()
        await flush()
    await flush()
    assert e.calls.count("renew_lease") == 2
    assert (await e.raw.get_run(run["id"]))["leaseUntil"] == iso(started + 40_000 + 60_000)
    gate.set()
    await e.time.drive(e.worker.settle())
    assert (await e.raw.get_run(run["id"]))["status"] == "completed"
    assert e.time.pending == 0


async def test_a_lost_claim_stops_without_writing_the_next_step_does_not_run_and_nothing_is_saved():
    e = Env()
    ran: list[str] = []
    holder: dict = {}

    async def a(ctx):
        ran.append("a")
        await e.raw.release_claim(holder["id"], (await e.raw.get_run(holder["id"]))["claimToken"])  # another instance took the run over
        return FlowStepPort(port="out", output={"text": "a"})

    async def b(ctx):
        ran.append("b")
        return FlowStepPort(port="out", output={})

    e.executors["a"], e.executors["b"] = a, b
    flow = await e.add_flow(chain([("a", "action.command", {"command": "x"}), ("b", "action.command", {"command": "y"})], **CMD))
    run = await e.add_run(flow)
    holder["id"] = run["id"]
    await e.worker.tick()
    await e.time.drive(e.worker.settle())
    assert ran == ["a"]
    after = await e.raw.get_run(run["id"])
    assert after["status"] == "running" and "a" not in after["state"]["steps"]
    assert [(r["nodeId"], r["status"]) for r in await rows_of(e, run["id"], 9)] == [("a", "running")]
    assert e.bus.types == ["flow:run-started"]


async def test_two_workers_on_one_store_never_advance_the_same_run_at_once():
    raw = MemoryFlowsStore()
    a = Env(store=raw, max_parallel_runs=7)
    b = Env(store=raw, max_parallel_runs=7)
    active: set[str] = set()
    seen: dict[str, int] = {}
    overlap = {"n": 0}

    def make():
        async def run(ctx):
            if ctx.run_id in active:
                overlap["n"] += 1
            active.add(ctx.run_id)
            seen[ctx.run_id] = seen.get(ctx.run_id, 0) + 1
            await flush()
            active.discard(ctx.run_id)
            return FlowStepPort(port="out", output={})
        return run

    a.executors["c"], b.executors["c"] = make(), make()
    flow = await a.add_flow(chain([("c", "action.command", {"command": "x"})], limits={"maxConcurrentRuns": 100}, **CMD))
    for _ in range(40):
        await a.add_run(flow)
    for _ in range(20):
        await asyncio.gather(a.worker.tick(), b.worker.tick())
        await asyncio.gather(a.time.drive(a.worker.settle()), b.time.drive(b.worker.settle()))
    assert overlap["n"] == 0
    assert len(seen) == 40 and all(n == 1 for n in seen.values())
    assert (await raw.list_runs(status="completed", paging=PageRequest(1, 1, 0)))["total"] == 40


async def test_max_parallel_runs_bounds_the_runs_advanced_at_once():
    e = Env(max_parallel_runs=3)
    now = {"n": 0, "peak": 0}

    async def c(ctx):
        now["n"] += 1
        now["peak"] = max(now["peak"], now["n"])
        for _ in range(3):
            await flush()
        now["n"] -= 1
        return FlowStepPort(port="out", output={})

    e.executors["c"] = c
    flow = await e.add_flow(chain([("c", "action.command", {"command": "x"})], limits={"maxConcurrentRuns": 100}, **CMD))
    for _ in range(12):
        await e.add_run(flow)
    for _ in range(60):
        await e.worker.tick()
        assert e.worker.running <= 3
        await flush()
    await e.time.drive(e.worker.settle())
    assert now["peak"] == 3
    assert (await e.raw.list_runs(status="completed", paging=PageRequest(1, 1, 0)))["total"] == 12


async def test_the_limits_of_a_flow_bound_its_concurrent_runs_each_tick_claims_only_the_free_slots():
    e = Env()
    e.executors["c"] = hang()
    flow = await e.add_flow(chain([("c", "action.command", {"command": "x"})], limits={"maxConcurrentRuns": 2}, **CMD))
    for _ in range(5):
        await e.add_run(flow)
    # The first claim does not know the limit yet (nothing compiled)
    assert await e.worker.tick() == 5
    await flush()
    await e.worker.drain()
    assert e.compiled.max_concurrent_runs(flow["id"]) == 2


async def test_drain_aborts_running_steps_releases_the_claims_and_leaves_no_timer():
    e = Env()
    seen = {}

    def c(ctx):
        seen["event"] = ctx.cancellation_event
        return hang()(ctx)

    e.executors["c"] = c
    flow = await e.add_flow(chain([("c", "action.command", {"command": "x"})], **CMD))
    run = await e.add_run(flow)
    e.worker.start()
    await e.worker.tick()
    await flush()
    assert (await e.raw.get_run(run["id"]))["claimToken"] is not None
    await e.worker.drain()
    assert seen["event"].is_set()
    got = await e.raw.get_run(run["id"])
    assert (got["status"], got["claimToken"], got["leaseUntil"]) == ("running", None, None)
    assert e.time.pending == 0
    assert await e.worker.tick() == 0


async def test_start_polls_every_worker_interval_and_wake_looks_at_once():
    e = Env()
    flow = await e.add_flow(chain([("s", "control.set", {"values": {"a": 1}})]))
    run = await e.add_run(flow)
    e.worker.start()
    e.worker.wake()
    e.time.fire_next()  # the wake-up (0 ms)
    await e.time.drive(e.worker.settle())
    await flush()
    assert (await e.raw.get_run(run["id"]))["status"] == "completed"
    await e.worker.drain()
    assert e.time.pending == 0


async def test_a_run_queued_by_the_service_wakes_the_worker():
    e = Env()
    service = FlowsService(e.raw, e.registry, RecordingBus(), type("P", (), {"has": lambda self, n: True})(), clock=e.time.now, on_run_queued=lambda: e.worker.wake())
    created = await service.create(SYSTEM_CALLER, {"name": "hello", "definition": chain([("s", "control.set", {"values": {"a": 1}}), ("done", "control.end", {"output": "ok"})])})
    await service.publish(SYSTEM_CALLER, created["id"])
    e.worker.start()
    run_id = (await service.start_run("hello", {}, SYSTEM_CALLER))["runId"]
    assert (await e.raw.get_run(run_id))["status"] == "queued"
    e.time.fire_next()
    await e.time.drive(e.worker.settle())
    await flush()
    got = await e.raw.get_run(run_id)
    assert (got["status"], got["output"]) == ("completed", "ok")
    await e.worker.drain()


async def test_a_wait_due_within_the_interval_wakes_the_worker_without_waiting_for_the_poll():
    e = Env()
    flow = await e.add_flow(chain([("w", "control.wait", {"duration": "1s"}), ("done", "control.end", {"output": "x"})]))
    run = await e.add_run(flow)
    e.worker.start()
    await e.worker.tick()
    await e.time.drive(e.worker.settle())
    assert (await e.raw.get_run(run["id"]))["status"] == "waiting"
    # The engine scheduled a wake-up at the due time (1 s), before the 2 s poll
    e.time.fire_next()
    await flush()
    await e.time.drive(e.worker.settle())
    assert (await e.raw.get_run(run["id"]))["status"] == "completed"
    await e.worker.drain()


# -- configs, errors and sizes -------------------------------------------------------------------------------------------

async def test_a_config_that_fails_after_rendering_is_config_error_with_the_problem_named_and_the_step_does_not_run():
    e = Env()
    ran = {"n": False}

    async def a(ctx):
        ran["n"] = True
        return FlowStepPort(port="out", output={})

    e.executors["a"] = a
    flow = await e.add_flow(chain([("a", "action.command", {"command": "{{ vars.missing }}"})], **CMD))
    done = await e.run_to_end((await e.add_run(flow))["id"])
    assert ran["n"] is False
    assert done["error"]["code"] == "config_error" and done["error"]["nodeId"] == "a" and "command" in done["error"]["message"]


async def test_a_step_type_without_an_executor_or_gone_fails_with_step_unavailable():
    e = Env(register=lambda r: r.register(FlowStepType(type="demo.noexec", title="N", group="demo", ports=["out"], config_schema={"type": "object"}), "demo"))
    flow = await e.add_flow(chain([("n", "demo.noexec")]))
    done = await e.run_to_end((await e.add_run(flow))["id"])
    assert (done["error"]["code"], done["error"]["nodeId"]) == ("step_unavailable", "n")
    gone = await e.add_flow(chain([("x", "nope.missing")]))
    err = (await e.run_to_end((await e.add_run(gone))["id"]))["error"]
    assert (err["code"], err["nodeId"]) == ("step_unavailable", "x")


async def test_a_thrown_plain_error_is_step_error_a_flow_step_error_keeps_its_code():
    e = Env()

    async def a(ctx):
        raise RuntimeError("kaput")

    e.executors["a"] = a
    flow = await e.add_flow(chain([("a", "action.command", {"command": "x"})], **CMD))
    err = (await e.run_to_end((await e.add_run(flow))["id"]))["error"]
    assert (err["code"], err["message"], err["nodeId"]) == ("step_error", "kaput", "a")


async def test_control_wait_past_time_resumes_at_once_bad_configs_are_config_error():
    e = Env(max_run_seconds=100 * 86_400)

    async def check(config):
        flow = await e.add_flow(chain([("w", "control.wait", config), ("done", "control.end", {"output": "{{ steps.w.output.resumedAt }}"})]))
        return await e.run_to_end((await e.add_run(flow))["id"])

    done = await check({"until": "2020-01-01T00:00:00Z"})
    assert (done["status"], done["output"]) == ("completed", "2026-12-24T10:00:00.000Z")
    for bad in ({"duration": "31d"}, {"until": "not a time"}, {"duration": "1m", "until": "2030-01-01T00:00:00Z"}, {}):
        failed = await check(bad)
        assert (failed["status"], failed["error"]["code"]) == ("failed", "config_error"), bad
    assert (await check({"duration": "30d"}))["status"] == "completed"


async def test_step_input_and_output_over_256_kb_are_truncated_the_full_output_feeds_the_state():
    e = Env()
    big = "x" * 300_000

    async def a(ctx):
        return FlowStepPort(port="out", output={"text": big})

    e.executors["a"] = a
    flow = await e.add_flow(chain([("a", "action.command", {"command": "{{ trigger.input.big }}"}), ("done", "control.end", {"output": "{{ len(steps.a.output.text) }}"})], **CMD))
    run = await e.add_run(flow, trigger={"kind": "manual", "input": {"big": big}, "data": {"big": big}})
    done = await e.run_to_end(run["id"])
    assert done["output"] == 300_000
    row = (await rows_of(e, run["id"], 1))[0]
    assert row["output"]["truncated"] is True and row["input"]["truncated"] is True
    assert len(row["output"]["preview"]) == 4096
    assert done["state"]["steps"]["a"]["output"] == {"text": big}


async def test_an_output_over_1_mb_fails_the_step_with_step_error():
    e = Env()

    async def a(ctx):
        return FlowStepPort(port="out", output={"text": "x" * 1_100_000})

    e.executors["a"] = a
    flow = await e.add_flow(chain([("a", "action.command", {"command": "x"})], **CMD))
    err = (await e.run_to_end((await e.add_run(flow))["id"]))["error"]
    assert (err["code"], err["nodeId"]) == ("step_error", "a")


async def test_a_state_over_4_mb_fails_the_run_with_state_too_large():
    e = Env()
    ids = ["a1", "a2", "a3", "a4", "a5"]

    def make():
        async def run(ctx):
            return FlowStepPort(port="out", output={"text": "y" * 900_000})
        return run

    for i in ids:
        e.executors[i] = make()
    flow = await e.add_flow(chain([(i, "action.command", {"command": "x"}) for i in ids], **CMD))
    done = await e.run_to_end((await e.add_run(flow))["id"])
    assert (done["status"], done["error"]["code"]) == ("failed", "state_too_large")


async def test_control_if_cannot_read_secrets_validation_says_secret_not_allowed_and_the_root_is_absent_when_the_condition_is_rendered():
    from qodalis_server_flows.validate import FlowValidationContext, validate_definition

    e = Env(secrets={"TOKEN": "xyz12"})
    definition = {
        "schema": 1,
        "nodes": [{"id": "trigger", "type": "trigger.manual", "config": {}}, {"id": "c", "type": "control.if", "config": {"condition": "secrets.TOKEN"}},
                  {"id": "t", "type": "control.set", "config": {"values": {"ok": True}}}],
        "edges": [{"id": "e1", "from": "trigger", "to": "c", "port": "out"}, {"id": "e2", "from": "c", "to": "t", "port": "true"}]}
    context = FlowValidationContext(has_permission=lambda _p: True)
    assert [(i["code"], i["nodeId"], i["field"]) for i in validate_definition(definition, e.registry, context)] == [("secret_not_allowed", "c", "condition")]
    flow = await e.add_flow(definition)
    done = await e.run_to_end((await e.add_run(flow))["id"])
    # the secret was never read: the condition saw null
    assert done["state"]["vars"] == {}
    # anything but a bare reference is secret_expression, here and at run time
    wrapped = {**definition, "nodes": [{**n, "config": {"condition": "upper(secrets.TOKEN) == 'XYZ12'"}} if n["id"] == "c" else n for n in definition["nodes"]]}
    assert [i["code"] for i in validate_definition(wrapped, e.registry, context)] == ["secret_expression"]


async def test_secrets_are_rendered_into_the_config_and_masked_in_step_rows_and_run_errors_a_3_character_secret_is_not_masked():
    e = Env(secrets={"API_KEY": "sekret-value-123", "PIN": "abc"})
    logs: list[str] = []

    async def a(ctx):
        assert ctx.config["command"] == "curl sekret-value-123 abc"  # the step really received the secret
        ctx.logger.info("using sekret-value-123")
        raise FlowStepError("command_failed", "denied for sekret-value-123 and abc")

    class Log:
        def debug(self, *a): ...
        def info(self, m, *a): logs.append(m)
        def warning(self, *a): ...
        def error(self, *a): ...

    e.executors["a"] = a
    e.engine.logger = Log()
    flow = await e.add_flow(chain([("a", "action.command", {"command": "curl {{ secrets.API_KEY }} {{ secrets.PIN }}"})], **CMD))
    run = await e.add_run(flow)
    done = await e.run_to_end(run["id"])
    assert done["error"] == {"code": "command_failed", "message": "denied for *** and abc", "nodeId": "a"}
    row = (await rows_of(e, run["id"], 5))[0]
    assert row["input"] == {"command": "curl *** abc"}
    assert row["error"] == {"code": "command_failed", "message": "denied for *** and abc"}
    assert logs == ["using ***"]
    assert "sekret" not in json.dumps(done["error"])


async def test_a_secret_in_a_step_output_is_masked_in_the_row():
    e = Env(secrets={"API_KEY": "sekret-value-123"})

    async def a(ctx):
        return FlowStepPort(port="out", output={"text": f"echo {ctx.config['command']}"})

    e.executors["a"] = a
    flow = await e.add_flow(chain([("a", "action.command", {"command": "{{ secrets.API_KEY }}"})], **CMD))
    run = await e.add_run(flow)
    await e.run_to_end(run["id"])
    assert (await rows_of(e, run["id"], 5))[0]["output"] == {"text": "echo ***"}


async def test_a_step_receives_the_identity_of_the_flow_with_the_permissions_it_grants_and_the_same_context_shape():
    e = Env()
    seen = {}

    async def a(ctx):
        seen["ctx"] = ctx
        return FlowStepPort(port="out", output={})

    e.executors["a"] = a
    flow = await e.add_flow(chain([("a", "action.command", {"command": "x"})], variables={"k": 1}, **CMD), "my-flow")
    run = await e.add_run(flow)
    await e.run_to_end(run["id"])
    ctx = seen["ctx"]
    assert (ctx.caller.user_id, ctx.caller.user_name, list(ctx.caller.permissions)) == ("flow:my-flow", "flow:my-flow", ["commands:execute"])
    assert ctx.flow == {"id": flow["id"], "name": "my-flow", "version": 1}
    assert (ctx.run_id, ctx.node_id) == (run["id"], "a")
    assert ctx.context.vars == {"k": 1}
    assert ctx.context.secrets is None


async def test_run_events_carry_the_correlation_id_of_the_run_on_the_envelope_and_the_data_of_the_contract():
    e = Env()

    async def a(ctx):
        raise FlowStepError("command_failed", "bad")

    e.executors["a"] = a
    flow = await e.add_flow(chain([("w", "control.wait", {"duration": "1m"}), ("a", "action.command", {"command": "x"})], **CMD), "evt")
    run = await e.add_run(flow, hops=2)
    await e.run_to_end(run["id"])
    assert e.bus.types == ["flow:run-started", "flow:run-waiting", "flow:run-failed"]
    for event in e.events:
        assert event["options"].correlation_id == run["correlationId"] and event["options"].hops == 2
        assert event["audience"].permission == "flows:read"
        assert (event["data"]["flowId"], event["data"]["name"], event["data"]["runId"]) == (flow["id"], "evt", run["id"])
    assert [x["data"]["status"] for x in e.events] == ["running", "waiting", "failed"]
    assert e.events[2]["data"]["error"]["code"] == "command_failed" and e.events[2]["data"]["error"]["nodeId"] == "a"
    assert "error" not in e.events[0]["data"]


async def test_completed_runs_announce_themselves():
    e = Env()
    flow = await e.add_flow(chain([("s", "control.set", {"values": {"a": 1}})]))
    await e.run_to_end((await e.add_run(flow))["id"])
    assert e.bus.types == ["flow:run-started", "flow:run-completed"]


# -- cancel, masked state, limits kept with the flow ---------------------------------------------------------------------

async def test_a_run_waiting_30_days_ends_cancelled_on_the_next_tick_after_cancel():
    e = Env(max_run_seconds=100 * 86_400)
    flow = await e.add_flow(chain([("w", "control.wait", {"duration": "30d"}), ("s", "control.set", {"values": {"a": 1}})]))
    run = await e.add_run(flow)
    start = e.time.ms
    await e.worker.tick()
    await e.time.drive(e.worker.settle())
    assert (await e.raw.get_run(run["id"]))["status"] == "waiting"
    await e.raw.request_cancel(run["id"])
    await e.worker.tick()
    await e.time.drive(e.worker.settle())
    assert (await e.raw.get_run(run["id"]))["status"] == "cancelled"
    assert e.time.ms == start
    assert [(r["nodeId"], r["status"]) for r in await rows_of(e, run["id"], 5)] == [("w", "cancelled")]


async def test_a_queued_run_behind_a_full_flow_ends_cancelled_without_waiting_for_a_slot():
    e = Env()
    e.executors["c"] = hang()
    flow = await e.add_flow(chain([("c", "action.command", {"command": "x"})], limits={"maxConcurrentRuns": 1}, **CMD))
    worker = FlowWorker(e.store, e.engine, e.time.now, {"workerIntervalMs": 2000, "maxParallelRuns": 10}, lambda _f: 1, timer=e.time.timer)
    first = await e.add_run(flow)
    second = await e.add_run(flow)
    assert await worker.tick() == 1
    await flush()
    assert (await e.raw.get_run(second["id"]))["status"] == "queued"
    await e.raw.request_cancel(second["id"])
    assert await worker.tick() == 1
    await flush()
    await flush()
    assert (await e.raw.get_run(second["id"]))["status"] == "cancelled"
    assert (await e.raw.get_run(first["id"]))["status"] == "running"
    await worker.drain()


async def test_secret_values_leave_the_saved_state_and_the_output_and_later_steps_see_stars():
    e = Env(secrets={"API_KEY": "sekret-value-123"})

    async def a(ctx):
        return FlowStepPort(port="out", output={"echoed": str(ctx.config["command"])})

    e.executors["a"] = a
    definition = chain([("s", "control.set", {"values": {"note": "x"}}), ("a", "action.command", {"command": "use {{ secrets.API_KEY }}"}),
                        ("done", "control.end", {"output": "out {{ steps.a.output.echoed }}"})], **CMD)
    flow = await e.add_flow(definition)
    done = await e.run_to_end((await e.add_run(flow))["id"])
    assert "sekret-value-123" not in json.dumps(done)
    assert done["state"]["vars"] == {"note": "x"}
    assert done["state"]["steps"]["a"] == {"output": {"echoed": "use ***"}}
    assert done["output"] == "out use ***"


async def test_a_failed_step_error_with_a_secret_in_it_is_masked_in_the_saved_state():
    e = Env(secrets={"API_KEY": "sekret-value-123"})

    async def a(ctx):
        raise FlowStepError("command_failed", "bad sekret-value-123")

    e.executors["a"] = a
    definition = chain([("a", "action.command", {"command": "{{ secrets.API_KEY }}"}), ("b", "control.set", {"values": {"m": "{{ steps.a.error.message }}"}})], **CMD)
    definition["nodes"][1]["policy"] = {"onError": "continue"}
    flow = await e.add_flow(definition)
    done = await e.run_to_end((await e.add_run(flow))["id"])
    assert "sekret" not in json.dumps(done)
    assert done["state"]["steps"]["a"] == {"error": {"code": "command_failed", "message": "bad ***"}}


async def test_cold_start_five_queued_runs_of_a_never_compiled_flow_limited_to_two_start_only_two():
    e = Env()
    e.executors["c"] = hang()
    flow = await e.add_flow(chain([("c", "action.command", {"command": "x"})], limits={"maxConcurrentRuns": 2}, **CMD))
    await e.raw.set_flow_state(flow["id"], {"limits": {"maxConcurrentRuns": 2, "overlap": "queue", "maxQueued": 1000}}, iso(e.time.ms))
    columns = {r["id"]: r["limits"]["maxConcurrentRuns"] for r in await e.raw.list_trigger_flows()}
    worker = FlowWorker(e.store, e.engine, e.time.now, {"workerIntervalMs": 2000, "maxParallelRuns": 10}, lambda i: columns.get(i) or e.compiled.max_concurrent_runs(i), timer=e.time.timer)
    assert e.compiled.compiles == 0
    for _ in range(5):
        await e.add_run(flow)
    assert await worker.tick() == 2
    await flush()
    assert await worker.tick() == 0
    await worker.drain()


# -- secrets -------------------------------------------------------------------------------------------------------------

def test_secrets_resolve_from_the_host_then_the_environment_then_the_service_a_missing_one_is_none():
    class Service:
        def get(self, name):
            return "from-service" if name == "C" else None

    resolve = create_secret_resolver(host={"A": "from-host"}, env={"QD_FLOW_SECRET_B": "from-env", "QD_FLOW_SECRET_A": "env-a"}, service=Service())
    assert [resolve("A"), resolve("B"), resolve("C"), resolve("D")] == ["from-host", "from-env", "from-service", None]
    assert create_secret_resolver(host=lambda n: "fn" if n == "X" else None, env={})("X") == "fn"
    assert create_secret_resolver(env={}, service=lambda n: f"svc-{n}")("Q") == "svc-Q"
    assert create_secret_resolver(host={}, env={})("constructor") is None


def test_the_masker_replaces_values_of_4_or_more_characters_longest_first_deep():
    masker = SecretMasker()
    for value in ("abc", "pass", "password1"):
        masker.add(value)
    assert masker.value({"a": "my password1 and pass and abc", "b": ["pass"], "c": 5, "d": None}) == {"a": "my *** and *** and abc", "b": ["***"], "c": 5, "d": None}


async def test_a_claim_that_completes_during_shutdown_starts_nothing_and_is_released():
    e = Env()
    flow = await e.add_flow(chain([("s", "control.set", {"values": {"a": 1}}), ("done", "control.end")]))
    run = await e.add_run(flow)
    gate = asyncio.Event()
    real = e.raw.claim_runs

    async def slow(*args, **kwargs):
        got = await real(*args, **kwargs)
        await gate.wait()
        return got

    e.raw.claim_runs = slow
    ticking = asyncio.ensure_future(e.worker.tick())
    await flush()
    draining = asyncio.ensure_future(e.worker.drain())
    await flush()
    gate.set()
    assert await ticking == 0
    await draining
    assert e.worker.running == 0
    got = await e.raw.get_run(run["id"])
    assert (got["status"], got["claimToken"], got["leaseUntil"]) == ("running", None, None)  # released, claimable by the next start
    assert await rows_of(e, run["id"]) == []  # and no step ran


async def test_a_dispose_that_overlaps_the_start_leaves_no_sweep_or_refresh_loop():
    from qodalis_server_flows import QdFlowsBuilder

    class SlowStore(MemoryFlowsStore):
        gate = asyncio.Event()

        async def ready(self) -> None:
            await self.gate.wait()

    plugin = QdFlowsBuilder().use_store(SlowStore()).build()
    before = {t for t in asyncio.all_tasks()}
    starting = asyncio.ensure_future(plugin.start())
    await flush()
    disposing = asyncio.ensure_future(plugin.dispose())
    await flush()
    SlowStore.gate.set()
    await asyncio.gather(starting, disposing, return_exceptions=True)
    await flush()
    leaked = [t for t in asyncio.all_tasks() - before if not t.done() and t is not asyncio.current_task()]
    assert leaked == []


async def test_a_step_that_finishes_in_the_moment_its_timeout_fires_keeps_its_result_and_does_not_run_twice():
    e = Env()
    flow = await e.add_flow(chain([("c", "action.command", {"command": "x"}), ("done", "control.end")], **CMD))
    run = await e.add_run(flow)
    calls = {"n": 0}

    async def c(ctx):
        calls["n"] += 1
        for handle, _at, callback in list(e.time._timers):
            if getattr(callback, "__name__", "") == "on_timeout":
                e.time.timer.clear(handle)
                callback()  # the timeout fires ...
        return FlowStepPort(port="out", output={"text": "ok"})  # ... as the step finishes

    e.executors["c"] = c
    done = await e.run_to_end(run["id"])
    assert (done["status"], calls["n"]) == ("completed", 1)


async def test_max_run_days_bounds_a_signal_wait_with_no_deadline():
    from qodalis_server_abstractions import FlowStepWait

    async def ask(ctx):
        return FlowStepWait(signal=True)

    def register(r):
        r.register(FlowStepType(type="demo.ask", title="Ask", group="demo", ports=["out", "timeout"], config_schema={"type": "object"}), "demo")

    e = Env(max_run_days=30, register=register, executors={"ask": ask})
    flow = await e.add_flow(chain([("ask", "demo.ask", {}), ("s", "control.set", {"values": {"a": 1}})]))
    run = await e.add_run(flow)
    await e.worker.tick()
    await e.time.drive(e.worker.settle())
    parked = await e.raw.get_run(run["id"])
    assert parked["status"] == "waiting"
    assert parse_iso(parked["wakeAt"]) == parse_iso(parked["startedAt"]) + 30 * 86_400_000 + 1
    done = await e.run_to_end(run["id"])
    assert (done["status"], done["error"]["code"], done["error"]["message"]) == ("timed_out", "run_timeout", "the run is older than 30 days")
    assert [r["status"] for r in await rows_of(e, run["id"], 5)] == ["timed_out"]


async def test_a_later_wake_up_never_replaces_a_nearer_one_and_a_nearer_one_replaces_a_later():
    e = Env()
    e.worker.start()
    base = e.time.pending
    e.worker.wake(5_000)
    assert e.time.pending == base + 1
    e.worker.wake(60_000)  # later: the pending one stays
    assert e.time.pending == base + 1
    timers = sorted(at for _h, at, _cb in e.time._timers)
    assert any(abs(at - (e.time.ms + 5_000)) < 1 for at in timers) and not any(abs(at - (e.time.ms + 60_000)) < 1 for at in timers)
    e.worker.wake(100)  # nearer: it replaces the pending one
    assert e.time.pending == base + 1
    assert any(abs(at - (e.time.ms + 100)) < 1 for _h, at, _cb in e.time._timers) and not any(abs(at - (e.time.ms + 5_000)) < 1 for _h, at, _cb in e.time._timers)
    await e.worker.drain()


async def test_the_runs_in_flight_are_held_by_claim_token_and_run_id():
    e = Env()
    flow = await e.add_flow(chain([("c", "action.command", {"command": "x"}), ("done", "control.end")], **CMD))
    run = await e.add_run(flow)
    gate = asyncio.Event()

    async def c(ctx):
        await gate.wait()
        return FlowStepPort(port="out", output={"text": "ok"})

    e.executors["c"] = c
    await e.worker.tick()
    await flush()
    [key] = list(e.worker._in_flight)
    assert key.endswith(f":{run['id']}") and key != run["id"]
    gate.set()
    await e.time.drive(e.worker.settle())
    assert e.worker.running == 0


async def test_a_step_waiting_for_its_next_attempt_is_closed_with_its_run_cancelled_for_a_cancel():
    e = Env(max_run_days=30)

    async def a(ctx):
        raise FlowStepError("http_status", "no")

    e.executors["a"] = a
    definition = chain([("a", "action.command", {"command": "x"}), ("s", "control.set", {"values": {"a": 1}})], **CMD)
    definition["nodes"][1]["policy"] = {"retries": 2, "retryDelay": "10m"}
    flow = await e.add_flow(definition)
    run = await e.add_run(flow)
    await e.worker.tick()
    await e.time.drive(e.worker.settle())
    assert (await e.raw.get_run(run["id"]))["status"] == "waiting"
    assert [r["status"] for r in await rows_of(e, run["id"], 5)] == ["waiting"]
    await e.raw.request_cancel(run["id"])
    done = await e.run_to_end(run["id"])
    assert done["status"] == "cancelled"
    assert [r["status"] for r in await rows_of(e, run["id"], 5)] == ["cancelled"]


async def test_an_inline_step_a_plugin_added_has_the_step_timeout_and_the_abort_signal_like_any_other():
    async def hang_inline(ctx):
        await ctx.cancellation_event.wait()
        raise RuntimeError("aborted")

    def register(r):
        r.register(FlowStepType(type="demo.hang", title="Hang", group="demo", ports=["out"], config_schema={"type": "object"}, inline=True, execute=hang_inline), "demo")

    e = Env(register=register)
    definition = chain([("h", "demo.hang", {}), ("s", "control.set", {"values": {"a": 1}})])
    definition["nodes"][1]["policy"] = {"timeout": "5s"}
    flow = await e.add_flow(definition)
    done = await e.run_to_end((await e.add_run(flow))["id"])
    assert done["status"] == "failed" and done["error"]["code"] == "step_timeout" and done["error"]["nodeId"] == "h"


async def test_what_the_end_of_a_run_owes_others_is_done_before_the_final_save_and_repeated_when_a_crash_interrupted_it():
    seen: list[dict] = []
    state = {"fail": True}
    holder: dict = {}

    async def on_run_end(run, flags):
        seen.append({"saved": (await holder["e"].raw.get_run(run["id"]))["status"], "status": run["status"]})
        if state["fail"]:
            raise RuntimeError("the database went away")

    e = Env()
    holder["e"] = e
    e.engine.on_run_end = on_run_end
    flow = await e.add_flow(chain([("s", "control.set", {"values": {"a": 1}})]))
    # the end is owed to a parent: the run was started by a flow
    run = await e.add_run(flow, trigger={"kind": "flow", "parent": {"runId": "p", "nodeId": "n", "visit": 1}, "wait": True})
    await e.worker.tick()
    await e.time.drive(e.worker.settle())
    # the first end failed before the final save: the run is still running, claimed, and nothing was told as final
    assert (await e.raw.get_run(run["id"]))["status"] == "running"
    assert seen == [{"saved": "running", "status": "completed"}]
    state["fail"] = False
    e.time.ms += 120_000
    done = await e.run_to_end(run["id"])
    assert done["status"] == "completed"
    assert seen == [{"saved": "running", "status": "completed"}, {"saved": "running", "status": "completed"}]


async def test_max_run_seconds_counts_the_active_time_across_claims():
    async def make(second: int):
        e = Env(max_run_seconds=100)

        async def a(ctx):
            e.time.ms += 70_000
            return FlowStepPort(port="out", output={})

        async def b(ctx):
            e.time.ms += second * 1000
            return FlowStepPort(port="out", output={})

        e.executors["a"], e.executors["b"] = a, b
        flow = await e.add_flow(chain([("a", "action.command", {"command": "x"}), ("w", "control.wait", {"duration": "1h"}), ("b", "action.command", {"command": "y"}),
                                       ("c", "control.set", {"values": {"done": True}})], **CMD))
        return await e.run_to_end((await e.add_run(flow))["id"])

    slow = await make(50)
    assert slow["status"] == "timed_out" and slow["error"]["code"] == "run_timeout" and slow["error"]["message"] == "the run was active for more than 100 seconds"
    assert (await make(20))["status"] == "completed"


# -- why a run waits (contract 23.1) ---------------------------------------------------------------------------------------

def _stub_types(registry) -> None:
    from qodalis_server_abstractions import FlowStepType

    registry.register(FlowStepType(type="human.task", title="Task", group="People", ports=["approve", "reject", "timeout"], config_schema={"type": "object", "properties": {}}, execute=None))


async def _parked(e: Env, steps: list, **extra) -> dict:
    flow = await e.add_flow(chain(steps, **extra))
    run = await e.add_run(flow)
    await e.worker.tick()
    await e.time.drive(e.worker.settle())
    return await e.raw.get_run(run["id"])


async def test_a_parked_run_says_what_it_waits_for_by_kind_and_the_claim_clears_it():
    from qodalis_server_flows.waiting import waiting_for
    from qodalis_server_abstractions import FlowStepWait

    e = Env(register=_stub_types)

    async def task(ctx):
        return FlowStepWait(signal=True, note={"taskId": "t-1", "title": "Review the order", "actors": {"users": ["ann"], "groups": ["finance"]}})

    async def event(ctx):
        return FlowStepWait(signal=True, until="2026-12-26T10:00:00.000Z", note={"event": "order:paid", "match": {"data.id": 7}})

    async def child(ctx):
        return FlowStepWait(signal=True, note={"runId": "child-1", "flow": "billing"})

    for node_id, kind, executor in (("review", "task", task), ("wait", "event", event), ("sub", "subflow", child)):
        e.executors[node_id] = executor
    cases = [("review", "human.task", {}, "task"), ("wait", "control.waitForEvent", {"event": "order:paid", "timeout": "1d"}, "event"), ("sub", "control.subflow", {"flow": "billing"}, "subflow")]
    seen = {}
    for node_id, type_, config, kind in cases:
        run = await _parked(e, [(node_id, type_, config)], permissions=["flows:run"])
        assert run["status"] == "waiting" and run["waitKind"] == kind and run["waitNodeId"] == node_id, run["error"]
        seen[kind] = await waiting_for(run, e.raw, e.time.now)
    assert seen["task"]["ref"] == "t-1" and seen["task"]["detail"] == "Review the order: users ann; groups finance"
    assert seen["task"]["data"] == {"title": "Review the order", "actors": {"users": ["ann"], "groups": ["finance"]}}
    assert seen["event"]["ref"] == "order:paid" and seen["event"]["data"] == {"type": "order:paid", "match": {"data.id": 7}} and seen["event"]["until"] == "2026-12-26T10:00:00.000Z"
    assert seen["subflow"]["ref"] == "child-1" and seen["subflow"]["data"] == {"flow": "billing"}
    # a timer; the wait row of the clock
    timer = await _parked(e, [("w", "control.wait", {"duration": "5m"})])
    answer = await waiting_for(timer, e.raw, e.time.now)
    assert (answer["kind"], answer["nodeId"], answer["until"], answer["detail"]) == ("timer", "w", "2026-12-24T10:05:00.000Z", "until 2026-12-24T10:05:00.000Z") and "data" not in answer
    # the claim clears it
    e.time.ms += 400_000
    await e.worker.tick()
    await e.time.drive(e.worker.settle())
    after = await e.raw.get_run(timer["id"])
    assert after["status"] == "completed" and after["waitKind"] is None and after["waitRef"] is None and after["waitData"] is None


async def test_a_failed_step_waiting_for_its_next_attempt_is_a_retry_wait_with_the_error():
    from qodalis_server_flows.waiting import waiting_for

    e = Env()

    async def fail(ctx):
        raise FlowStepError("http_status", "the server answered 503 " + "x" * 400)

    e.executors["a"] = fail
    definition = chain([("a", "action.command", {"command": "x"})], **CMD)
    definition["nodes"][1]["policy"] = {"retries": 3, "retryDelay": "1m"}
    flow = await e.add_flow(definition)
    await e.add_run(flow)
    await e.worker.tick()
    await e.time.drive(e.worker.settle())
    run = (await e.raw.list_runs(flow_id=flow["id"]))["items"][0]
    run = await e.raw.get_run(run["id"])
    flow_id = run["flowId"]
    assert run["status"] == "waiting" and run["waitKind"] == "retry"
    answer = await waiting_for(run, e.raw, e.time.now)
    assert answer["data"]["attempt"] == 1 and answer["data"]["maxAttempts"] == 4 and len(answer["data"]["error"]) <= 200
    assert answer["detail"].startswith("attempt 1 of 4: the server answered 503") and len(answer["detail"]) <= 200
    assert flow_id


async def test_a_queued_run_waits_for_a_slot_or_for_a_worker_and_other_runs_say_nothing():
    from qodalis_server_flows.waiting import waiting_for

    e = Env()
    flow = await e.add_flow(chain([("a", "control.wait", {"duration": "1h"})]))
    busy = await e.add_run(flow, status="waiting", wakeAt="2026-12-24T11:00:00.000Z")
    queued = await e.add_run(flow)
    row = {**queued}
    slot = await waiting_for(row, e.raw, e.time.now, {flow["id"]: 1}, lambda _f: 1)
    assert slot["kind"] == "queue" and slot["detail"] == "1 of 1 runs of this flow are active" and slot["data"] == {"active": 1, "max": 1}
    assert await waiting_for(row, e.raw, e.time.now, {flow["id"]: 0}, lambda _f: 1) is None
    e.time.ms += 11_000
    worker = await waiting_for(row, e.raw, e.time.now, {flow["id"]: 0}, lambda _f: 1)
    assert worker["kind"] == "worker" and worker["detail"] == "no worker picked it up"
    assert await waiting_for({**busy, "status": "completed"}, e.raw, e.time.now) is None


def test_wait_data_is_at_most_2_kb_a_long_match_or_actors_are_replaced_and_the_error_is_cut_never_dropped():
    from qodalis_server_flows.waiting import MAX_WAIT_DATA_BYTES, seal_wait_data

    big_match = {f"data.field{i}": "v" * 50 for i in range(80)}
    sealed = seal_wait_data({"type": "order:paid", "match": big_match})
    assert sealed == {"type": "order:paid", "match": {"truncated": True}}
    small = {"type": "order:paid", "match": {"data.id": 7}}
    assert seal_wait_data(small) == small
    many = {"title": "Review", "actors": {"users": [f"user{i}" for i in range(400)], "groups": []}}
    assert seal_wait_data(many) == {"title": "Review", "actors": {"truncated": True}}
    retry = seal_wait_data({"attempt": 1, "maxAttempts": 3, "error": "e" * 900})
    assert len(retry["error"]) == 200 and retry["attempt"] == 1
    assert len(json.dumps(seal_wait_data({"type": "t", "match": big_match})).encode()) <= MAX_WAIT_DATA_BYTES
    assert seal_wait_data(None) is None and seal_wait_data({}) is None
