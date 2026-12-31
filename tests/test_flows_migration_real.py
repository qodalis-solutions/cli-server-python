"""Flows migration step 13 (what a plugin made a flow from, ``RecipeJson``) on SQLite and, with the variables set, REAL PostgreSQL, MySQL and SQL Server (Node: flows-migration-real.test.ts).  Opt in with
``QD_TEST_POSTGRES``, ``QD_TEST_MYSQL`` and ``QD_TEST_MSSQL`` (the URL forms are in ``test_site_real_databases.py``); without them every case is skipped.  Each case has a table
prefix of its own and drops its tables."""

from __future__ import annotations

import os
import uuid
from typing import Any

import pytest

from qodalis_server_databases import column_exists
from qodalis_server_databases.plugin import open_connection
from qodalis_server_flows.sql_store import SqlFlowsStore
from qodalis_server_site.migrations import index_exists

from .test_flows_store import flow

ENV = {"postgres": "QD_TEST_POSTGRES", "mysql": "QD_TEST_MYSQL", "mssql": "QD_TEST_MSSQL"}
KINDS = ["sqlite", *[pytest.param(k, marks=pytest.mark.skipif(not os.environ.get(v), reason=f"{v} is not set")) for k, v in ENV.items()]]
AT = "2026-12-31T10:00:00.000Z"


def _q(kind: str, name: str) -> str:
    return f"`{name}`" if kind == "mysql" else f"[{name}]" if kind == "mssql" else f'"{name}"'


class Case:
    def __init__(self, kind: str, connection: Any, close: Any) -> None:
        self.kind, self.connection, self.close_ = kind, connection, close
        self.prefix = "f" + uuid.uuid4().hex[:8]
        self.store = SqlFlowsStore(connection, table_prefix=self.prefix)

    async def steps(self) -> list:
        return await self.store.migration_source.load()

    async def run(self, fn: Any) -> Any:
        async with self.connection.session() as db:
            return await fn(db)

    async def has_scope_index(self) -> bool:
        return await self.run(lambda db: index_exists(db, self.store.names["Flows"], f"IX_{self.store.names['Flows']}_Scope", None))

    async def has_scope_columns(self) -> bool:
        return await self.run(lambda db: column_exists(db, self.store.names["Flows"], "ScopePlugin", None))

    async def has_recipe_column(self) -> bool:
        return await self.run(lambda db: column_exists(db, self.store.names["Flows"], "RecipeJson", None))

    async def tables(self, db: Any) -> list[str]:
        if self.kind == "sqlite":
            rows = await db.query("SELECT name AS t FROM sqlite_master WHERE type = 'table' AND name LIKE ?", [self.prefix + "%"])
        elif self.kind == "mssql":
            rows = await db.query("SELECT name AS t FROM sys.tables WHERE name LIKE ?", [self.prefix + "%"])
        elif self.kind == "mysql":
            rows = await db.query("SELECT table_name AS t FROM information_schema.tables WHERE table_schema = DATABASE() AND table_name LIKE ?", [self.prefix + "%"])
        else:
            rows = await db.query("SELECT table_name AS t FROM information_schema.tables WHERE table_schema = current_schema() AND table_name LIKE ?", [self.prefix + "%"])
        return [r["t"] for r in rows]

    async def drop(self) -> None:
        async def go(db: Any) -> None:
            for table in await self.tables(db):
                await db.exec(f"DROP TABLE {_q(self.kind, table)}")

        try:
            await self.run(go)
        finally:
            result = self.close_()
            if hasattr(result, "__await__"):
                await result


@pytest.fixture(params=KINDS)
async def case(request, tmp_path):
    url = str(tmp_path / "flows.db") if request.param == "sqlite" else os.environ[ENV[request.param]]
    connection, close = await open_connection(request.param, url, str(tmp_path))
    c = Case(request.param, connection, close)
    try:
        yield c
    finally:
        await c.drop()


async def test_steps_1_to_13_go_up_from_nothing_step_13_down_and_up_again_twice(case):
    steps = await case.steps()
    assert [s.id for s in steps] == [str(i) for i in range(1, 14)]
    for step in steps:
        await case.run(step.up)
    assert await case.has_recipe_column()
    for _ in range(2):
        await case.run(steps[12].down)
        assert not await case.has_recipe_column()
        await case.run(steps[12].up)
        assert await case.has_recipe_column()


async def test_steps_12_and_13_can_run_again_up_twice_and_down_twice_after_a_partial_failure(case):
    steps = await case.steps()
    for step in steps[:11]:
        await case.run(step.up)
    # up twice: the second run is a no-op (a step that stopped half way on MySQL, whose DDL commits at once, is run again at the next start)
    for _ in range(2):
        await case.run(steps[11].up)
        await case.run(steps[12].up)
    assert await case.has_scope_columns() and await case.has_scope_index() and await case.has_recipe_column()
    # a step that stopped after its columns: the index is missing, the run goes on
    async def drop_index(db: Any) -> None:
        d = db.dialect
        on = f" ON {_q(case.kind, case.store.names['Flows'])}" if d in ("mysql", "mssql") else ""
        await db.exec(f"DROP INDEX {_q(case.kind, 'IX_' + case.store.names['Flows'] + '_Scope')}{on}")

    await case.run(drop_index)
    await case.run(steps[11].up)
    assert await case.has_scope_index()
    # down twice: the second run is a no-op
    for _ in range(2):
        await case.run(steps[12].down)
        await case.run(steps[11].down)
    assert not await case.has_recipe_column() and not await case.has_scope_columns() and not await case.has_scope_index()


async def test_a_flow_of_step_12_is_upgraded_to_13_it_keeps_its_data_reads_no_recipe_and_takes_a_recipe(case):
    await case.store.ready()  # every step of the plugin
    steps = await case.steps()
    await case.store.insert_flow(flow(id="f1", title=f"Flow \U0001F600"))
    await case.store.insert_flow(flow(id="f2"))
    # back to the released schema (step 12): the column is gone and the flows are still there
    await case.run(steps[12].down)
    assert not await case.has_recipe_column()
    assert (await case.store.get_flow("f1"))["title"] == "Flow \U0001F600"
    # the upgrade: the column comes back empty, the rows read without a recipe, and a recipe is kept after it
    await case.run(steps[12].up)
    assert "recipe" not in (await case.store.get_flow("f2"))
    await case.store.set_flow_state("f2", {"recipe": {"recipe": "notify-me", "params": {}, "hash": "h"}}, AT)
    assert (await case.store.get_flow("f2"))["recipe"]["recipe"] == "notify-me"
    got = await case.store.get_flow("f1")
    assert got["name"] == "flow-f1" and got["title"] == "Flow \U0001F600" and "recipe" not in got
