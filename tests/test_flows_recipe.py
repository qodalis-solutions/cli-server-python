"""A flow made by a plugin from a recipe: the marker stays while the draft is what the recipe made and is cleared by the first other change; test runs;
the marker through the stores and the HTTP API.  Port of ``flows-recipe.test.ts`` (and the later review changes: the HTTP API drops the marker, a test run
keeps ``maxQueued``)."""

from __future__ import annotations

import sqlite3

import pytest

from qodalis_server_flows.memory_store import MemoryFlowsStore
from qodalis_server_flows.sql_store import SqlFlowsStore

from .flows_helpers import admin, simple
from .test_flows_service import T, made, published
from .test_flows_store import close_db, flow, sqlite_adapter, at


def definition(message: str, **extra):
    return simple(variables={"message": message}, **extra)


async def test_the_marker_is_kept_by_a_save_of_the_same_draft_or_a_new_marker_cleared_by_another_change_and_not_copied_by_a_duplicate():
    t = await made(name="r1", definition=definition("a"))
    assert "recipe" not in t.flow
    t = T()
    flow_view = await t.service.create(admin, {"name": "r1", "definition": definition("a"), "recipe": {"recipe": "notify-me", "params": {"message": "a"}}})
    assert flow_view["recipe"]["recipe"] == "notify-me" and flow_view["recipe"]["params"] == {"message": "a"} and isinstance(flow_view["recipe"]["hash"], str)
    # the same definition again (only the title changes): kept
    same = await t.service.save_draft(admin, "r1", {"title": "New title", "definition": definition("a"), "expectedRevision": flow_view["draftRevision"]})
    assert same["recipe"]["recipe"] == "notify-me"
    # the plugin saves a changed draft with its new marker
    edited = await t.service.save_draft(admin, "r1", {"definition": definition("b"), "expectedRevision": same["draftRevision"], "recipe": {"recipe": "notify-me", "params": {"message": "b"}}})
    assert edited["recipe"]["params"] == {"message": "b"}
    copy = await t.service.duplicate(admin, "r1", {"name": "r1-copy"})
    assert "recipe" not in copy
    # someone changes the draft in the editor: the marker goes
    detached = await t.service.save_draft(admin, "r1", {"definition": definition("c"), "expectedRevision": edited["draftRevision"]})
    assert "recipe" not in detached
    assert "recipe" not in await t.service.get(admin, "r1")
    # a flow made without a recipe has none
    plain = await t.service.create(admin, {"name": "plain", "definition": definition("a")})
    assert "recipe" not in plain


async def test_restoring_a_version_keeps_the_marker_only_when_the_draft_is_again_what_the_recipe_made():
    t = T()
    view = await t.service.create(admin, {"name": "r2", "definition": definition("a"), "recipe": {"recipe": "x", "params": {}}})
    await t.service.publish(admin, "r2")
    other = await t.service.save_draft(admin, "r2", {"definition": definition("b"), "expectedRevision": view["draftRevision"]})
    assert "recipe" not in other
    restored = await t.service.restore(admin, "r2", 1)
    assert "recipe" not in restored  # the marker went with the change; a restore does not bring it back
    assert "recipe" not in await t.service.get(admin, "r2")
    # a restore of the draft the marker still describes keeps it
    kept = await t.service.create(admin, {"name": "r3", "definition": definition("a"), "recipe": {"recipe": "x", "params": {}}})
    await t.service.publish(admin, "r3")
    assert (await t.service.restore(admin, "r3", 1))["recipe"]["recipe"] == "x"
    assert kept["recipe"]["hash"] == (await t.service.get(admin, "r3"))["recipe"]["hash"]


async def test_a_recipe_without_a_name_is_no_marker():
    t = T()
    assert "recipe" not in await t.service.create(admin, {"name": "n1", "definition": definition("a"), "recipe": {"params": {}}})
    assert "recipe" not in await t.service.create(admin, {"name": "n2", "definition": definition("a"), "recipe": "notify-me"})


async def test_a_test_run_carries_test_true_in_its_input_and_ignores_overlap_but_max_queued_still_holds():
    t = await published(name="t1", definition=simple(limits={"maxQueued": 5, "overlap": "skip", "maxConcurrentRuns": 1}))
    first = await t.service.start_run("t1", {"input": {"a": 1}, "test": True})
    second = await t.service.start_run("t1", {"input": {"a": 2}, "test": True})
    assert first["runId"] != second["runId"]
    # without test, overlap: skip refuses the third
    with pytest.raises(Exception) as info:
        await t.service.start_run("t1", {"input": {}})
    assert getattr(info.value, "code", "") == "flow_busy"
    run = await t.service.run(admin, first["runId"])
    assert run["input"] == {"a": 1, "test": True} and run["trigger"]["data"] == {"a": 1, "test": True}
    # a test really does the work: the queue limit still holds
    full = await published(t, name="t2", definition=simple(limits={"maxQueued": 1, "overlap": "queue", "maxConcurrentRuns": 1}))
    await full.service.start_run("t2", {"input": {}, "test": True})
    with pytest.raises(Exception) as busy:
        await full.service.start_run("t2", {"input": {}, "test": True})
    assert getattr(busy.value, "code", "") == "flow_busy"


async def test_a_test_run_input_that_is_not_an_object_becomes_one():
    t = await published(name="t3")
    started = await t.service.start_run("t3", {"test": True})
    assert (await t.service.run(admin, started["runId"]))["input"] == {"test": True}


# -- the stores ------------------------------------------------------------------------------------------------------------

@pytest.fixture(params=["memory", "sqlite"])
async def store(request):
    if request.param == "memory":
        yield MemoryFlowsStore()
        return
    db = sqlite3.connect(":memory:", check_same_thread=False)
    sql = SqlFlowsStore(sqlite_adapter(db))
    await sql.ready()
    yield sql
    await close_db(db)


MARKER = {"recipe": "email-me", "params": {"to": "a@b.c"}, "hash": "abc"}


async def test_a_store_keeps_the_marker_in_get_list_update_and_set_flow_state(store):
    plain = flow(id="p")
    marked = flow(id="m", recipe=dict(MARKER))
    await store.insert_flow(plain)
    await store.insert_flow(marked)
    assert "recipe" not in await store.get_flow("p")
    assert (await store.get_flow("m"))["recipe"] == MARKER
    rows = {r["id"]: r for r in (await store.list_flows())["items"]}
    assert "recipe" not in rows["p"] and rows["m"]["recipe"] == MARKER
    # a full update without the marker clears it, with a marker sets it
    gone = {**await store.get_flow("m"), "updatedAt": at(1)}
    del gone["recipe"]
    assert await store.update_flow(gone, 1)
    assert "recipe" not in await store.get_flow("m")
    back = {**await store.get_flow("m"), "recipe": dict(MARKER), "updatedAt": at(2)}
    assert await store.update_flow(back, 2)
    assert (await store.get_flow("m"))["recipe"] == MARKER
    # set_flow_state: set, then clear with None
    assert await store.set_flow_state("p", {"recipe": {**MARKER, "hash": "z"}}, at(3))
    assert (await store.get_flow("p"))["recipe"]["hash"] == "z"
    assert await store.set_flow_state("p", {"recipe": None}, at(4))
    assert "recipe" not in await store.get_flow("p")


async def test_the_action_stamp_changes_when_an_action_is_updated_within_the_same_timestamp(store):
    if isinstance(store, MemoryFlowsStore):
        pytest.skip("one process: the memory store has no other instance to tell")
    stamp_at = "2026-12-24T10:00:00.000Z"
    action = {"id": "id-a", "name": "a", "title": "a", "group": "Custom", "definition": {"name": "a", "run": {"type": "command", "commands": ["echo"]}}, "revision": 1,
              "createdAt": stamp_at, "createdBy": "ann", "updatedAt": stamp_at, "updatedBy": "ann"}
    await store.insert_action(action)
    before = await store.action_stamp()
    assert await store.update_action({**action, "title": "changed", "revision": 2}, 1)
    after = await store.action_stamp()
    assert before["count"] == after["count"]
    assert before != after


async def test_migration_13_adds_the_recipe_column_and_goes_down_again():
    from qodalis_server_flows.sql_store import flows_migrations, table_names

    raw = sqlite3.connect(":memory:", check_same_thread=False)
    conn = sqlite_adapter(raw)
    names = table_names()
    steps = {m.id: m for m in await flows_migrations(names).load()}
    async with conn.session() as db:
        for i in range(1, 13):
            await steps[str(i)].up(db)
    cols = lambda: [r[1] for r in raw.execute(f'PRAGMA table_info("{names["Flows"]}")')]  # noqa: E731
    assert "RecipeJson" not in cols()
    async with conn.session() as db:
        await steps["13"].up(db)
    assert "RecipeJson" in cols()
    async with conn.session() as db:
        await steps["13"].down(db)
    assert "RecipeJson" not in cols()
    await close_db(raw)
