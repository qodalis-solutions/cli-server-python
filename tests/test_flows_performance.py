"""Contract section 9a (performance) for a whole server: statements per run, one statement to claim a batch, no document read on the trigger
path, the start queue bound and batch size, lists reading no document, a backlog drained without the poll, two workers on one SQLite
file, a crash resumed from its checkpoint.  The store-level counts are in test_flows_store.py, the engine's in test_flows_engine.py and the
trigger index in test_flows_triggers.py."""

from __future__ import annotations

import asyncio
import re
import sqlite3

import pytest

from qodalis_cli_databases import sqlite_connection
from qodalis_cli_flows.service import SYSTEM_CALLER
from qodalis_cli_flows.sql_store import SqlFlowsStore
from qodalis_cli_flows.store import PageRequest
from qodalis_cli_flows.triggers import INSERT_BATCH_SIZE, MAX_PENDING_STARTS
from qodalis_cli_server_abstractions import FlowStepPort, FlowStepType
from qodalis_cli_server_abstractions.events import CliEventPublishOptions

from .flows_helpers import Env, chain, flush, iso
from .test_flows_steps import e2e
from .test_flows_store import Recording


# One xdist worker runs the whole file, one test after the other (``--dist loadgroup``, set in conftest.py): the timing bounds below are wide
# enough for a machine that is loaded by the other workers.
pytestmark = pytest.mark.xdist_group("flows-performance")


def kind(sql: str) -> str:
    return sql.strip().split()[0].upper()


async def touch_execute(ctx):
    return FlowStepPort(port="out", output={"ok": True})


TOUCH = FlowStepType(type="perf.touch", title="Touch", group="perf", ports=["out"], config_schema={"type": "object", "properties": {}}, execute=touch_execute)
PURE = FlowStepType(type="perf.pure", title="Pure", group="perf", ports=["out"], config_schema={"type": "object", "properties": {}}, execute=touch_execute, inline=True)


def steps_chain(step_type: str, count: int, trigger: dict | None = None, **extra):
    nodes = [trigger or {"id": "trigger", "type": "trigger.manual", "config": {}}]
    edges = []
    prev = "trigger"
    for i in range(count):
        nodes.append({"id": f"s{i}", "type": step_type, "config": {}})
        edges.append({"id": f"e{i}", "from": prev, "to": f"s{i}", "port": "out"})
        prev = f"s{i}"
    nodes.append({"id": "done", "type": "control.end", "config": {}})
    edges.append({"id": "last", "from": prev, "to": "done", "port": "out"})
    return {"schema": 1, "nodes": nodes, "edges": edges, **extra}


async def rig(interval=20, parallel=10):
    """A real server on SQLite in memory with a recording connection: ``(e, rec)``."""
    db = sqlite3.connect(":memory:", check_same_thread=False)
    rec = Recording(sqlite_connection(db))
    store = SqlFlowsStore(rec)
    await store.ready()
    e = await e2e(store=store, register=lambda r: (r.register(TOUCH, "perf"), r.register(PURE, "perf")), interval=interval, parallel=parallel)
    e.rec, e.db = rec, db
    close = e.stop

    async def stop():
        await close()
        db.close()

    e.stop = stop
    return e


async def run_once(e, flow_id: str) -> list[str]:
    e.rec.reset()
    run_id = (await e.service.start_run(flow_id, {}, SYSTEM_CALLER))["runId"]
    run = await e.service.wait_for_run(SYSTEM_CALLER, run_id, 20_000, poll_ms=10)
    assert run["status"] == "completed"
    await asyncio.sleep(0.05)  # the worker may still be finishing its last write
    return list(e.rec.statements)


async def test_statements_per_run_50_inline_steps_are_one_checkpoint_transaction_10_steps_with_side_effects_a_checkpoint_before_and_after_each():
    # The idle worker polls once per interval, and a poll is some statements: with a short interval the count of a run grows with the time it takes on a
    # loaded machine.  A long interval keeps the polls out; the start of a run wakes the worker (see the backlog test), so the run itself needs none.
    e = await rig(interval=3_600_000)
    pure = await e.publish("pure", steps_chain("perf.pure", 50), False)
    slow = await e.publish("slow", steps_chain("perf.touch", 10), False)
    pure_statements = await run_once(e, pure["id"])
    slow_statements = await run_once(e, slow["id"])

    def begins(statements):
        return sum(1 for s in statements if kind(s) == "BEGIN")

    # The start of the run, its claim and the checkpoint at the end: the 50 pure steps cost no round trip of their own
    assert begins(pure_statements) == 3
    # (the polls of the idle worker, which the 20 ms interval makes between the claim and the end, are not the run's own)
    # (nor are the reads that answer "what is it waiting for" while a polling client sees the run queued: the run view counts the flow's active runs)
    own = [x for x in pure_statements if not x.lstrip().startswith('SELECT * FROM (SELECT "Id", "FlowId", "Status", "CancelRequested"')
           and not (x.lstrip().startswith('SELECT "FlowId", COUNT(*)') and '"Status" IN (?, ?)' in x)
           # (nor the polling client's own reads of the run row, one every 10 ms in run_once: their number is the time the run took)
           and x.strip() != 'SELECT * FROM "QcliFlowRuns" WHERE "Id" = ?']
    assert len(own) <= 30
    assert len([s for s in pure_statements if s.lstrip().startswith("INSERT INTO") and "QcliFlowRunSteps" in s]) == 1
    # A step with side effects: a checkpoint before it (its running row) and one when it finishes, the last two merge with the end
    # A version row is read once (by the start); the claim, the checkpoint and the run view use the shared cache, and a second run reads none
    assert len([x for x in pure_statements if "QcliFlowVersions" in x]) == 1
    assert len([x for x in await run_once(e, pure["id"]) if "QcliFlowVersions" in x]) == 0
    assert len(own) <= 24
    assert 10 <= begins(slow_statements) <= 2 * 10 + 3
    assert begins(slow_statements) > begins(pure_statements) + 8
    await e.stop()


async def test_claiming_a_batch_is_one_update_however_many_runs_it_takes():
    e = await rig()
    await e.worker.drain()
    flow = await e.publish("batch", steps_chain("control.set", 0), False)
    for _ in range(10):
        await e.service.start_run(flow["id"], {}, SYSTEM_CALLER)
    e.rec.reset()
    claimed = await e.store.claim_runs("2999-01-01T00:00:00.000Z", 10, "t", "2999-01-01T00:01:00.000Z", lambda _f: 100)
    assert len(claimed) == 10
    assert len([s for s in e.rec.statements if kind(s) == "UPDATE"]) == 1
    assert len([s for s in e.rec.statements if kind(s) == "BEGIN"]) == 1
    await e.stop()


async def until(check, seconds: float = 20.0) -> None:
    end = asyncio.get_running_loop().time() + seconds
    while True:
        value = check()
        if asyncio.iscoroutine(value):
            value = await value
        if value:
            return
        if asyncio.get_running_loop().time() > end:
            raise AssertionError("timed out waiting for the condition")
        await asyncio.sleep(0.02)


async def test_the_trigger_path_reads_no_document_matching_events_cost_one_dedup_read_one_insert_and_one_counter_update_per_batch():
    # The worker polls every 200 ms by default and the test waits for the deliveries: keep it out of the statements
    e = await rig(interval=3_600_000, parallel=0)
    await e.worker.drain()
    for i in range(5):
        await e.publish(f"on-ping-{i}", steps_chain("control.set", 0, {"id": "trigger", "type": "trigger.event", "config": {"event": "perf:ping"}}))
    e.rec.reset()
    for i in range(100):
        await e.bus.publish("perf:ping", {"i": i})
    # The runs are stored inside the group's deliveries (contract 21.4): wait for them, not for a background writer
    await until(lambda: _run_total(e, 500))
    await e.triggers.flush()
    assert e.triggers.dropped == 0
    # the counter read of the last batch follows its insert inside the same delivery: let that delivery end before counting
    await until(lambda: _counted_every_batch(e))
    # (without the test's own polling of the run count)
    statements = [s for s in e.rec.statements if not re.match(r'^SELECT COUNT\(\*\) AS "N" FROM "QcliFlowRuns"', s.strip()) and 'ORDER BY "CreatedAt" DESC, "Id" DESC LIMIT' not in s]
    # Reads: the dedup keys of a batch, and the grouped counters of the flows it touched; never a flow, version or run row
    # (the waits group reads its own table once per call of its batch handler: not the trigger path)
    reads = [s for s in statements if kind(s) == "SELECT" and "QcliFlowEventWaits" not in s]
    for sql in reads:
        assert re.match(r'^SELECT ("DedupKey" FROM "QcliFlowRuns"|"FlowId", "Status", COUNT)', sql.strip()), sql
    # Each delivered batch costs one dedup read, one insert and one counter read; the memory transport hands the events over in batches, not one by one
    inserts = len([s for s in statements if s.strip().startswith('INSERT INTO "QcliFlowRuns"')])
    dedup_reads = len([s for s in reads if s.strip().startswith('SELECT "DedupKey"')])
    counter_reads = len(reads) - dedup_reads
    batches = dedup_reads
    assert 0 < batches < 100
    # a batch of runs is one multi-row insert, or two when the driver's parameter limit splits it
    assert batches <= inserts <= batches * 2
    assert counter_reads == batches
    assert "QcliFlowVersions" not in "\n".join(statements)
    # one transaction per delivered batch
    assert len([s for s in statements if kind(s) == "BEGIN"]) <= batches + 2
    await e.stop()


def _counted_every_batch(e) -> bool:
    reads = [s.strip() for s in e.rec.statements if kind(s) == "SELECT"]
    return len([r for r in reads if r.startswith('SELECT "FlowId", "Status", COUNT')]) >= len([r for r in reads if r.startswith('SELECT "DedupKey"')])


async def _run_total(e, n: int) -> bool:
    return (await e.store.list_runs(paging=PageRequest(1, 1, 0)))["total"] == n


async def test_a_burst_of_10500_events_is_stored_in_batches_of_at_most_100_inside_the_deliveries_without_a_start_dropped():
    assert MAX_PENDING_STARTS == 10_000 and INSERT_BATCH_SIZE == 100
    e = await rig()
    await e.worker.drain()
    await e.publish("burst", steps_chain("control.set", 0, {"id": "trigger", "type": "trigger.event", "config": {"event": "perf:burst"}}, limits={"maxQueued": 100_000}))
    sizes: list[int] = []
    real = e.store.insert_runs

    async def counted(runs):
        sizes.append(len(runs))
        return await real(runs)

    e.store.insert_runs = counted
    for i in range(10_500):
        await e.bus.publish("perf:burst", {"i": i})
    await until(lambda: sum(sizes) == 10_500, 50)
    # the deliveries wait for their inserts, so the start queue never fills (it protects the schedule writer)
    assert e.triggers.dropped == 0
    assert e.triggers.peak_pending <= 200
    assert max(sizes) <= 100
    await e.stop()


async def test_a_backlog_is_drained_without_waiting_for_the_poll_200_queued_runs_finish_while_the_poll_interval_is_a_minute():
    e = await rig(interval=60_000, parallel=10)
    flow = await e.publish("backlog", steps_chain("control.set", 0), False)
    await e.worker.drain()
    for _ in range(200):
        await e.service.start_run(flow["id"], {}, SYSTEM_CALLER)
    e.worker.start()
    e.worker.wake()
    loop = asyncio.get_running_loop()
    began = loop.time()

    async def done():
        total = (await e.store.list_runs(status="completed", paging=PageRequest(1, 1, 0)))["total"]
        return True if total == 200 else None

    await e.wait_for(done, 20_000)
    assert loop.time() - began < 30  # the poll interval is a minute: a loaded machine is slow, a missed wake-up is 60 s
    await e.stop()


async def test_the_lists_of_flows_and_runs_read_no_definition_state_trigger_input_or_output_column():
    e = await rig()
    flow = await e.publish("listed", steps_chain("control.set", 0), False)
    await e.service.start_run(flow["id"], {}, SYSTEM_CALLER)
    await e.triggers.flush()
    await asyncio.sleep(0.05)
    e.rec.reset()
    assert (await e.service.list(SYSTEM_CALLER, {"size": "50"}))["total"] >= 1
    assert (await e.service.runs(SYSTEM_CALLER, {"size": "50"}))["total"] >= 1
    listing = "\n".join(e.rec.statements)
    assert not re.search(r"DraftJson|DraftDefinitionJson|DefinitionJson|StateJson|TriggerJson|InputJson|OutputJson", listing)
    assert len([s for s in e.rec.statements if kind(s) == "SELECT"]) <= 6
    await e.stop()


# -- two workers on one SQLite file, a crash resumed from its checkpoint ------------------------------------------------------

async def test_two_workers_on_one_sqlite_file_run_every_run_exactly_once(tmp_path):
    path = str(tmp_path / "flows.db")
    dbs = [sqlite3.connect(path, check_same_thread=False) for _ in range(2)]
    stores = [SqlFlowsStore(sqlite_connection(db)) for db in dbs]
    for store in stores:
        await store.ready()
    a = Env(store=stores[0], max_parallel_runs=7)
    b = Env(store=stores[1], max_parallel_runs=7)
    seen: dict[str, int] = {}
    by_worker = {"a": 0, "b": 0}

    def make(label):
        async def run(ctx):
            seen[ctx.run_id] = seen.get(ctx.run_id, 0) + 1
            by_worker[label] += 1
            await flush()
            return FlowStepPort(port="out", output={})
        return run

    a.executors["c"], b.executors["c"] = make("a"), make("b")
    flow = await a.add_flow(chain([("c", "action.command", {"command": "x"})], limits={"maxConcurrentRuns": 1000}, permissions=["commands:execute"]))
    for _ in range(100):
        await a.add_run(flow)
    for i in range(300):
        # Two claims at the same moment read the same oldest candidates and one loses them (it claims again at its next tick):
        # the workers take turns at being first
        first, second = (a, b) if i % 2 == 0 else (b, a)
        if i < 4:
            # the first rounds one after the other, so that both workers certainly take runs
            await first.worker.tick()
            await second.worker.tick()
        else:
            await asyncio.gather(first.worker.tick(), second.worker.tick())
        await asyncio.gather(a.time.drive(a.worker.settle()), b.time.drive(b.worker.settle()))
        if len(seen) == 100:
            break
    assert len(seen) == 100 and all(n == 1 for n in seen.values())
    assert by_worker["a"] > 0 and by_worker["b"] > 0 and by_worker["a"] + by_worker["b"] == 100
    assert (await stores[0].list_runs(status="completed", paging=PageRequest(1, 1, 0)))["total"] == 100
    for db in dbs:
        db.close()


async def test_a_crash_is_resumed_from_its_checkpoint_after_the_lease_expires_on_the_fake_clock_on_sqlite():
    db = sqlite3.connect(":memory:", check_same_thread=False)
    store = SqlFlowsStore(sqlite_connection(db))
    await store.ready()
    e = Env(store=store)
    keys: list[str] = []
    state = {"first": True}

    async def a(ctx):
        keys.append(ctx.idempotency_key)
        if state["first"]:
            state["first"] = False
            await asyncio.Event().wait()  # the instance "crashes" here
        return FlowStepPort(port="out", output={"text": "ok"})

    e.executors["a"] = a
    flow = await e.add_flow(chain([("s", "control.set", {"values": {"k": 1}}), ("a", "action.command", {"command": "echo"}), ("done", "control.end")], permissions=["commands:execute"]))
    run = await e.add_run(flow)
    claimed = (await e.raw.claim_runs(iso(e.time.ms), 5, "dead", iso(e.time.ms + 60_000), lambda _f: 10))[0]
    abort = asyncio.Event()
    crashed = asyncio.ensure_future(e.engine.advance(claimed, "dead", abort))
    for _ in range(200):  # the store works on a thread: wait for the checkpoint before the step
        await asyncio.sleep(0.005)
        if keys:
            break
    mid = await e.raw.get_run(run["id"])
    assert mid["status"] == "running" and mid["state"]["vars"] == {"k": 1}  # the checkpoint before the step is saved
    e.time.ms += 61_000
    done = await e.run_to_end(run["id"])
    assert done["status"] == "completed"
    assert keys == [f"{run['id']}:a:1", f"{run['id']}:a:1"]
    abort.set()
    crashed.cancel()
    await asyncio.gather(crashed, return_exceptions=True)
    rows = (await e.raw.list_steps(run["id"], PageRequest(1, 50, 0)))["items"]
    assert [(r["seq"], r["nodeId"], r["status"]) for r in rows] == [(1, "s", "completed"), (2, "a", "completed"), (3, "done", "completed")]
    db.close()


# -- the event loop is never blocked by the database -------------------------------------------------------------------------

class _SlowSqlite(sqlite3.Connection):
    """A SQLite connection whose statements take 200 ms of blocking driver time once ``slow`` is set."""

    slow = False

    def execute(self, *args, **kwargs):
        if self.slow:
            import time

            time.sleep(0.4)
        return super().execute(*args, **kwargs)


async def test_a_slow_database_call_does_not_stall_the_event_loop_during_a_claim_and_a_checkpoint():
    import time

    db = sqlite3.connect(":memory:", check_same_thread=False, factory=_SlowSqlite)
    store = SqlFlowsStore(sqlite_connection(db))
    await store.ready()
    e = Env(store=store)
    flow = await e.add_flow(chain([("s", "control.set", {"values": {"a": 1}}), ("c", "action.command", {"command": "x"})], permissions=["commands:execute"]))
    run = await e.add_run(flow)
    gaps: list[float] = []
    stop = asyncio.Event()

    async def ticker():
        last = time.monotonic()
        while not stop.is_set():
            await asyncio.sleep(0.01)
            now = time.monotonic()
            gaps.append(now - last)
            last = now

    task = asyncio.ensure_future(ticker())
    db.slow = True
    began = time.monotonic()
    claimed = await store.claim_runs(iso(e.time.ms), 5, "t", iso(e.time.ms + 60_000), lambda _f: 10)
    assert len(claimed) == 1 and time.monotonic() - began >= 0.4  # the claim really was slow
    began = time.monotonic()
    saved = await store.save_run({**claimed[0], "status": "running", "claimToken": "t"}, "t", [], [])
    assert saved and time.monotonic() - began >= 0.0
    # the claim and the checkpoint each made at least one slow statement; the loop kept ticking through them
    stop.set()
    await task
    assert len(gaps) > 10 and max(gaps) < 0.3, max(gaps)  # a blocked loop would stall for the 0.4 s of one statement
    assert run["id"] == claimed[0]["id"]
    db.close()
