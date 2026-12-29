"""The error paths of the four SQL providers on the real databases (Follow-up 8, B): a statement that fails must answer with the database's error at once, on
every path (execute, a script, explain, export) and for every kind of statement, whether it goes through a cursor or not.  Each test also proves the source still
works afterwards.  Runs per database with ``DX_IT_POSTGRES``, ``DX_IT_MYSQL``, ``DX_IT_MSSQL`` (a URI) and always for SQLite.  Everything it creates is named
``it_py8_ep_...`` (the table ``it_py8_ep_items``) and is dropped.  A port of the Node reference's ``data-explorer-real-error-paths.test.ts``."""

from __future__ import annotations

import re
import time
from typing import Any, Iterator

import pytest

from qodalis_server_data_explorer import DataExplorerExecutor, DataExplorerRegistry
from qodalis_server_data_explorer.data_explorer_operations import DataExplorerExplainRequest, DataExplorerExportRequest
from qodalis_server_data_explorer.data_explorer_run import DataExplorerRunOptions
from qodalis_server_abstractions import DataExplorerCaller, DataExplorerLanguage, DataExplorerProviderOptions

from .dx_it_worlds import DbWorld, make_worlds

ALICE = DataExplorerCaller(user_id="alice", user_name="Alice")
TIMEOUT = 20_000
FAST = 8.0
T = "it_py8_ep_items"
NOSUCH = "it_py8_ep_nosuch_table"
WORLDS = make_worlds("it_py8_ep_")


def failing(dialect: str) -> list[tuple[str, str]]:
    common = [("unknown column", f"SELECT nosuch FROM {T}"), ("unknown table", f"SELECT * FROM {NOSUCH}"), ("syntax error", "SELEC 1")]
    if dialect == "postgres":
        return [*common, ("division by zero", "SELECT 1/0 AS x"), ("explain of an unknown column", f"EXPLAIN SELECT nosuch FROM {T}"), ("explain analyze of a division by zero", "EXPLAIN ANALYZE SELECT 1/0 AS x"), ("show of an unknown setting", "SHOW it_py8_nosuch_setting")]
    if dialect == "mysql":
        return [*common, ("explain of an unknown column", f"EXPLAIN SELECT nosuch FROM {T}"), ("show of an unknown table", f"SHOW COLUMNS FROM {NOSUCH}")]
    if dialect == "mssql":
        return [*common, ("division by zero", "SELECT 1/0 AS x"), ("conversion error", "SELECT CAST('x' AS int) AS x")]
    return [*common, ("explain of an unknown column", f"EXPLAIN SELECT nosuch FROM {T}"), ("pragma of an unknown table", "SELECT * FROM pragma_table_info(1, 2, 3, 4)")]


def failing_writes(dialect: str) -> list[tuple[str, str]]:
    common = [("insert into an unknown table", f"INSERT INTO {NOSUCH} VALUES (1, 'x')"), ("update of an unknown column", f"UPDATE {T} SET nosuch = 1"), ("delete from an unknown table", f"DELETE FROM {NOSUCH}")]
    if dialect == "sqlite":
        return [*common, ("insert of too many values", f"INSERT INTO {T} VALUES (1, 'x', 3)")]
    return [*common, ("insert of a wrong type", f"INSERT INTO {T} VALUES ('not a number', 'x')")]


def table_sql(dialect: str) -> list[str]:
    label = "nvarchar(10)" if dialect == "mssql" else "varchar(10)" if dialect == "mysql" else "text"
    return [f"CREATE TABLE {T} (id int, label {label})", f"INSERT INTO {T} VALUES (1,'a')", f"INSERT INTO {T} VALUES (2,'b')", f"INSERT INTO {T} VALUES (3,'c')"]


@pytest.fixture(scope="module", autouse=True)
def tables() -> Iterator[None]:
    done: list[DbWorld] = []
    try:
        for w in WORLDS.values():
            w.run([f"DROP TABLE IF EXISTS {T}"])
            w.run(table_sql(w.dialect))
            done.append(w)
        yield
    finally:
        for w in done:
            w.run([f"DROP TABLE IF EXISTS {T}"])
            w.cleanup()


def executor_of(world: DbWorld) -> DataExplorerExecutor:
    registry = DataExplorerRegistry()
    for name, read_only in (("ro", True), ("rw", False)):
        registry.register(world.make(), DataExplorerProviderOptions(
            name=name, description=name, language=DataExplorerLanguage.SQL, dialect=world.dialect, default_output_format="json", read_only=read_only,
            timeout=TIMEOUT, max_rows=1000, export_max_rows=1000,
        ))
    return DataExplorerExecutor(registry)


async def still_works(ex: DataExplorerExecutor, source: str) -> None:
    ok = await ex.execute_async({"source": source, "query": f"SELECT count(*) AS n FROM {T}"}, ALICE)
    assert ok.success is True, str(ok.error)
    assert int(ok.rows[0][0]) == 3


def not_a_timeout(error: Any) -> None:
    assert not re.search(r"timed out|timeout", str(error), re.IGNORECASE), error


CASES = [(db, n, t) for db, w in WORLDS.items() for n, t in failing(w.dialect)]
WRITES = [(db, n, t) for db, w in WORLDS.items() for n, t in failing_writes(w.dialect)]
EXPORTS = [(db, n, t) for db, n, t in CASES if re.match(r"^(EXPLAIN|SELECT nosuch)", t)]


@pytest.mark.parametrize(("db", "name", "text"), CASES, ids=[f"{d}: execute: {n}" for d, n, _ in CASES])
async def test_execute_answers_the_databases_error_at_once(db: str, name: str, text: str) -> None:
    ex = executor_of(WORLDS[db])
    t = time.monotonic()
    r = await ex.execute_async({"source": "ro", "query": text}, ALICE)
    assert time.monotonic() - t < FAST, f"{text} took {time.monotonic() - t:.1f} s (the timeout is {TIMEOUT} ms)"
    assert r.success is False
    not_a_timeout(r.error)
    await still_works(ex, "ro")


@pytest.mark.parametrize(("db", "name", "text"), WRITES, ids=[f"{d}: write: {n}" for d, n, _ in WRITES])
async def test_a_write_that_fails_answers_the_databases_error_at_once(db: str, name: str, text: str) -> None:
    ex = executor_of(WORLDS[db])
    t = time.monotonic()
    r = await ex.execute_async({"source": "rw", "query": text}, ALICE, DataExplorerRunOptions(trusted=True))
    assert time.monotonic() - t < FAST, f"{text} took {time.monotonic() - t:.1f} s"
    assert r.success is False
    not_a_timeout(r.error)
    await still_works(ex, "rw")


@pytest.mark.parametrize("db", sorted(WORLDS))
async def test_a_script_that_fails_on_its_second_statement_answers_at_once(db: str) -> None:
    ex = executor_of(WORLDS[db])
    text = f"SELECT 1 AS a;\nSELECT nosuch FROM {T}" + ("" if WORLDS[db].dialect == "mssql" else ";")
    t = time.monotonic()
    r = await ex.execute_async({"source": "ro", "query": text}, ALICE)
    assert time.monotonic() - t < FAST
    assert r.success is False
    not_a_timeout(r.error)
    await still_works(ex, "ro")


@pytest.mark.parametrize("db", sorted(WORLDS))
async def test_explain_answers_the_databases_error_at_once(db: str) -> None:
    ex = executor_of(WORLDS[db])
    t = time.monotonic()
    plan = await ex.explain(DataExplorerExplainRequest("ro", f"SELECT nosuch FROM {T}"), ALICE)
    assert time.monotonic() - t < FAST
    assert plan.success is False
    not_a_timeout(plan.error)
    await still_works(ex, "ro")


@pytest.mark.parametrize(("db", "name", "text"), EXPORTS, ids=[f"{d}: export: {n}" for d, n, _ in EXPORTS])
async def test_export_answers_the_databases_error_at_once(db: str, name: str, text: str) -> None:
    ex = executor_of(WORLDS[db])
    out: list[Any] = []

    async def on_rows(columns: Any, rows: list[Any]) -> None:
        out.extend(rows)

    t = time.monotonic()
    r = await ex.export_rows(DataExplorerExportRequest("ro", query=text), ALICE, DataExplorerRunOptions(), on_rows)
    assert time.monotonic() - t < FAST, f"{text} took {time.monotonic() - t:.1f} s"
    assert r.success is False
    not_a_timeout(r.error)
    await still_works(ex, "ro")
