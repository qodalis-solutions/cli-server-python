"""The SQL tasks store: column widths, LIKE escaping, migrations that run again, table names, and a status deleted while a task is written into it
(two connections on one SQLite file: real concurrency).  The shared contract suite is in ``test_tasks_store.py``."""

from __future__ import annotations

import asyncio
import re
import sqlite3
from typing import Any

import pytest

from qodalis_cli_tasks.sql_store import TASKS_MIGRATION_SOURCE, TASKS_TABLES, SqlTasksStore, like_escape, table_names, tasks_migrations
from qodalis_cli_tasks.store import StatusGoneError

from .tasks_helpers import at, change, close_db, new_task, open_store, paging, seed, sqlite_adapter


class _Recorder:
    """A session that records the DDL it is given and finds no table or index."""

    def __init__(self, dialect: str) -> None:
        self.dialect = dialect
        self.ddl: list[str] = []

    async def query(self, sql: str, params: Any = (), *args: Any, **kwargs: Any) -> list:
        return []

    async def exec(self, script: str) -> None:
        self.ddl.append(script)


async def _migrations(source: Any) -> list[Any]:
    return list(await source.load())


async def test_sizes_source_and_source_ref_for_the_utf16_units_of_their_code_point_limits_on_sql_server():
    first = (await _migrations(tasks_migrations()))[0]
    db = _Recorder("mssql")
    await first.up(db)
    tasks = next(s for s in db.ddl if s.startswith("CREATE TABLE") and "QcliTasksTasks" in s)
    source = re.search(r"\[Source\] nvarchar\((\d+)\)", tasks)
    source_ref = re.search(r"\[SourceRef\] nvarchar\((\d+)\)", tasks)
    assert source and int(source.group(1)) >= 128
    assert source_ref and int(source_ref.group(1)) >= 400


async def test_ranks_are_compared_by_code_unit_on_every_dialect():
    first = (await _migrations(tasks_migrations()))[0]
    expect = {"postgres": 'COLLATE "C"', "mysql": "ascii_bin", "mssql": "BIN2"}
    for dialect, collation in expect.items():
        db = _Recorder(dialect)
        await first.up(db)
        tasks = next(s for s in db.ddl if s.startswith("CREATE TABLE") and "QcliTasksTasks" in s)
        rank = re.search(r"(?:\[|\"|`)Rank(?:\]|\"|`) ([^,]*?) NOT NULL", tasks)
        assert rank and collation in rank.group(1), dialect


def test_escapes_the_escape_character_percent_underscore_and_bracket():
    assert like_escape("50%_[ab]!") == "50!%!_![ab]!!"


def test_names_the_tables_with_the_prefix_and_the_migration_source():
    assert TASKS_MIGRATION_SOURCE == "qcli-tasks"
    assert table_names() == {base: f"QcliTasks{base}" for base in TASKS_TABLES}
    assert table_names("X")["Projects"] == "XTasksProjects"
    assert set(TASKS_TABLES) == {"Projects", "Members", "Statuses", "Labels", "Tasks", "Assignees", "TaskLabels", "Comments", "Activity", "Watchers", "Mentions", "ReminderRuns"}


async def test_a_query_with_a_bracket_or_percent_finds_the_literal_text():
    opened = await open_store("sqlite")
    store = opened.store
    s = await seed(store)
    pid, sid = s.project["id"], s.statuses[0]["id"]
    await store.create_task(new_task(pid, sid, title="[ab] literal"), at(1))
    await store.create_task(new_task(pid, sid, title="a plain one"), at(2))
    await store.create_task(new_task(pid, sid, title="100% done"), at(3))
    base = {"scope": {"all": True}, "sort": {"field": "number", "desc": False}, "paging": paging(1, 50), "startOfToday": at(0), "endOfToday": at(0), "endOfWeek": at(0)}
    assert [t["title"] for t in (await store.list_tasks({**base, "q": "[ab]"}))["items"]] == ["[ab] literal"]
    assert [t["title"] for t in (await store.list_tasks({**base, "q": "0%"}))["items"]] == ["100% done"]
    assert (await store.list_tasks({**base, "q": "_"}))["total"] == 0
    await opened.close()


async def test_creates_the_indexes_that_are_missing_when_a_migration_runs_again():
    db = sqlite3.connect(":memory:", check_same_thread=False)
    connection = sqlite_adapter(db)
    first = (await _migrations(tasks_migrations()))[0]

    def names() -> list[str]:
        return sorted(r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type = 'index' AND name LIKE '%QcliTasks%'").fetchall())

    async with connection.session() as session:
        await first.up(session)
    everything = names()
    assert "UX_QcliTasksTasks_ProjectId_Number" in everything
    db.execute("DROP INDEX UX_QcliTasksTasks_ProjectId_Number")
    db.execute("DROP INDEX IX_QcliTasksMentions_TaskId")
    assert "UX_QcliTasksTasks_ProjectId_Number" not in names()
    async with connection.session() as session:
        await first.up(session)
    assert names() == everything
    await close_db(db)


async def test_migration_2_creates_the_reminder_runs_and_the_history_lists_both():
    opened = await open_store("sqlite")
    rows = opened.store.connection.inner
    async with rows.session() as session:
        tables = {r["name"] for r in await session.query("SELECT name FROM sqlite_master WHERE type = 'table'")}
    assert "QcliTasksReminderRuns" in tables and "QcliTasksTasks" in tables
    migrations = await _migrations(tasks_migrations())
    assert [m.id for m in migrations] == ["1", "2", "3"]
    await opened.close()


async def test_claims_a_day_once_by_a_primary_key_insert_and_prunes_old_runs():
    opened = await open_store("sqlite")
    store = opened.store
    assert await store.claim_reminder_run("2026-12-26", at(1)) is True
    assert await store.claim_reminder_run("2026-12-26", at(2)) is False
    assert await store.claim_reminder_run("2026-12-27", at(3)) is True
    assert await store.prune_reminder_runs(at(2)) == 1
    assert await store.claim_reminder_run("2026-12-26", at(4)) is True
    await opened.close()


# -- a status deleted while a task is written into it (two connections on one file) ------------------------------------------------

async def _two_stores(tmp_path: Any) -> tuple[SqlTasksStore, SqlTasksStore, list[sqlite3.Connection]]:
    path = str(tmp_path / "tasks.db")
    dbs = [sqlite3.connect(path, check_same_thread=False, timeout=20) for _ in range(2)]
    stores = [SqlTasksStore(sqlite_adapter(db)) for db in dbs]
    for store in stores:
        await store.ready()
    return stores[0], stores[1], dbs


async def _consistent(store: SqlTasksStore, project_id: str, expected: int) -> None:
    listing = await store.list_tasks({"scope": {"all": True}, "sort": {"field": "created", "desc": False}, "paging": paging(1, 100), "startOfToday": at(0), "endOfToday": at(0),
                                      "endOfWeek": at(0), "projectId": project_id})
    assert listing["total"] == expected
    existing = {s["id"] for s in await store.list_statuses(project_id)}
    board = await store.board(project_id, 50)
    assert sum(len(c["items"]) for c in board) == expected
    for item in listing["items"]:
        assert item["statusId"] in existing


@pytest.mark.parametrize("round_", range(5))
async def test_a_move_into_a_status_that_is_deleted_at_the_same_time_is_refused_or_moved_on_and_no_task_points_at_a_missing_status(tmp_path, round_):
    a, b, dbs = await _two_stores(tmp_path)
    s = await seed(a)
    pid = s.project["id"]
    todo, review, done = s.statuses[1]["id"], s.statuses[2]["id"], s.statuses[3]["id"]
    task = await a.create_task(new_task(pid, todo), at(1))

    async def write() -> Any:
        try:
            return await a.update_task(task["id"], change(set={"statusId": review}, place={"statusId": review}))
        except StatusGoneError:
            return "gone"

    async def delete() -> Any:
        return await b.delete_status(pid, review, done, "set", at(3))

    wrote, _moved = await asyncio.gather(write(), delete())
    assert wrote == "gone" or wrote["ok"] is True
    await _consistent(a, pid, 1)
    found = await a.get_task({"id": task["id"]})
    assert found["statusId"] in ({todo, done} if wrote == "gone" else {done})
    for db in dbs:
        await close_db(db)


async def test_a_write_into_a_status_that_is_already_gone_raises_status_gone_and_changes_nothing(tmp_path):
    a, b, dbs = await _two_stores(tmp_path)
    s = await seed(a)
    pid = s.project["id"]
    todo, review, done = s.statuses[1]["id"], s.statuses[2]["id"], s.statuses[3]["id"]
    task = await a.create_task(new_task(pid, todo), at(1))
    await b.delete_status(pid, review, done, "keep", at(2))
    with pytest.raises(StatusGoneError):
        await a.update_task(task["id"], change(set={"statusId": review}))
    with pytest.raises(StatusGoneError):
        await a.update_task(task["id"], change(place={"statusId": review}))
    with pytest.raises(StatusGoneError):
        await a.create_task(new_task(pid, review), at(3))
    with pytest.raises(StatusGoneError):
        await a.delete_status(pid, todo, review, "keep", at(4))
    after = await a.get_task({"id": task["id"]})
    assert after["statusId"] == todo and after["version"] == 1
    assert (await a.get_project({"id": pid}))["nextNumber"] == 2
    await _consistent(a, pid, 1)
    for db in dbs:
        await close_db(db)


async def test_concurrent_creates_in_one_project_take_distinct_numbers_from_two_connections(tmp_path):
    a, b, dbs = await _two_stores(tmp_path)
    s = await seed(a)
    pid, sid = s.project["id"], s.statuses[0]["id"]
    made = await asyncio.gather(*[(a if i % 2 else b).create_task(new_task(pid, sid, rank=None), at(i + 1)) for i in range(12)])
    assert sorted(t["number"] for t in made) == list(range(1, 13))
    assert len({t["rank"] for t in made}) == 12
    for db in dbs:
        await close_db(db)
