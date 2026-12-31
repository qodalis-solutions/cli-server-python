"""Flows migration step 13 (what a plugin made a flow from, ``RecipeJson``) on REAL PostgreSQL, MySQL and SQL Server (Node: flows-migration-real.test.ts).  Opt in with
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

from .test_flows_store import flow

ENV = {"postgres": "QD_TEST_POSTGRES", "mysql": "QD_TEST_MYSQL", "mssql": "QD_TEST_MSSQL"}
KINDS = [pytest.param(k, marks=pytest.mark.skipif(not os.environ.get(v), reason=f"{v} is not set")) for k, v in ENV.items()]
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

    async def has_recipe_column(self) -> bool:
        return await self.run(lambda db: column_exists(db, self.store.names["Flows"], "RecipeJson", None))

    async def tables(self, db: Any) -> list[str]:
        if self.kind == "mssql":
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
async def case(request):
    connection, close = await open_connection(request.param, os.environ[ENV[request.param]], "")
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
