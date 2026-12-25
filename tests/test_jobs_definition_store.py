"""The job definition stores (memory, JSON file, SQLite): one suite against each."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import sqlite3
import tempfile
from typing import Any, Callable

import pytest

from qodalis_cli_databases import sqlite_connection
from qodalis_cli_jobs.definitions.sql_store import SqlJobDefinitionStore
from qodalis_cli_jobs.definitions.store import JsonJobDefinitionStore, MemoryJobDefinitionStore

DIRS: list[str] = []
CLOSERS: list[Callable[[], None]] = []


@pytest.fixture(autouse=True)
def _cleanup():
    yield
    for c in CLOSERS:
        c()
    CLOSERS.clear()
    for d in DIRS:
        shutil.rmtree(d, ignore_errors=True)
    DIRS.clear()


def tmp() -> str:
    d = tempfile.mkdtemp(prefix="qcli-jobdefs-")
    DIRS.append(d)
    return d


def definition(name: str, **extra: Any) -> dict[str, Any]:
    return {"name": name, "run": {"type": "command", "commands": ["echo hi"]}, **extra}


def record(name: str, revision: int = 1, version: int = 1, **extra: Any) -> tuple[dict[str, Any], dict[str, Any]]:
    d = definition(name, **extra)
    now = f"2026-12-24T10:00:0{version}.000Z"
    return ({"name": name, "definition": d, "revision": revision, "version": version, "createdAt": "2026-12-24T10:00:00.000Z", "createdBy": "ann", "updatedAt": now, "updatedBy": "ann"},
            {"name": name, "version": version, "definition": d, "savedAt": now, "savedBy": "ann", "note": None if version == 1 else f"v{version}"})


def make_memory() -> Any:
    return MemoryJobDefinitionStore()


def make_json() -> Any:
    return JsonJobDefinitionStore(tmp())


def make_sqlite() -> Any:
    db = sqlite3.connect(":memory:", check_same_thread=False)
    CLOSERS.append(db.close)
    return SqlJobDefinitionStore(sqlite_connection(db))


STORES = [pytest.param(make_memory, id="memory"), pytest.param(make_json, id="json file"), pytest.param(make_sqlite, id="sqlite")]


@pytest.mark.parametrize("make", STORES)
async def test_insert_get_list_by_name_a_duplicate_name_is_refused(make):
    store = make()
    await store.ready()
    a, b = record("b-job"), record("a-job")
    assert await store.insert(*a) is True
    assert await store.insert(*b) is True
    assert await store.insert(*a) is False
    assert (await store.get("a-job"))["definition"] == definition("a-job")
    assert await store.get("nope") is None
    assert [r["name"] for r in await store.list()] == ["a-job", "b-job"]


@pytest.mark.parametrize("make", STORES)
async def test_update_checks_the_revision_keeps_created_at_adds_a_version_a_stale_revision_changes_nothing(make):
    store = make()
    await store.ready()
    await store.insert(*record("j"))
    rec, ver = record("j", 2, 2, title="Two")
    assert await store.update({**rec, "createdAt": "ignored", "createdBy": "ignored"}, 1, ver) is True
    stale = record("j", 3, 3, title="Three")
    assert await store.update(stale[0], 1, stale[1]) is False
    ghost = record("ghost", 2, 2)
    assert await store.update(ghost[0], 1, ghost[1]) is False
    now = await store.get("j")
    assert (now["revision"], now["version"], now["createdAt"], now["createdBy"]) == (2, 2, "2026-12-24T10:00:00.000Z", "ann")
    assert now["definition"]["title"] == "Two"
    assert (await store.list_versions("j", 0, 10))["total"] == 2


@pytest.mark.parametrize("make", STORES)
async def test_versions_newest_first_paged_with_the_definition_on_one(make):
    store = make()
    await store.ready()
    await store.insert(*record("j"))
    for n in range(2, 6):
        rec, ver = record("j", n, n, title=f"T{n}")
        await store.update(rec, n - 1, ver)
    page = await store.list_versions("j", 0, 2)
    assert page["total"] == 5 and [v["version"] for v in page["items"]] == [5, 4]
    assert page["items"][0]["savedBy"] == "ann" and page["items"][0]["note"] == "v5" and "definition" not in page["items"][0]
    assert [v["version"] for v in (await store.list_versions("j", 4, 2))["items"]] == [1]
    assert (await store.get_version("j", 3))["definition"]["title"] == "T3"
    assert await store.get_version("j", 9) is None


@pytest.mark.parametrize("make", STORES)
async def test_remove_deletes_the_definition_and_its_versions(make):
    store = make()
    await store.ready()
    a = record("j")
    await store.insert(*a)
    await store.remove("j")
    assert await store.get("j") is None
    assert (await store.list_versions("j", 0, 10))["total"] == 0
    await store.remove("j")
    assert await store.insert(*a) is True


@pytest.mark.parametrize("make", STORES)
async def test_documents_survive_nested_values_unicode_long_text(make):
    store = make()
    await store.ready()
    extra = {"description": "Ünïcode ✓ " * 500, "tags": ["a", "b"], "retry": {"times": 2, "delay": "1m", "strategy": "exponential"}}
    await store.insert(*record("j", 1, 1, **extra))
    assert (await store.get("j"))["definition"] == definition("j", **extra)


@pytest.mark.parametrize("make", STORES)
async def test_concurrent_updates_of_one_revision_one_wins(make):
    store = make()
    await store.ready()
    await store.insert(*record("j"))
    x, y = record("j", 2, 2, title="X"), record("j", 2, 2, title="Y")
    results = await asyncio.gather(store.update(x[0], 1, x[1]), store.update(y[0], 1, y[1]))
    assert len([r for r in results if r]) == 1
    assert (await store.list_versions("j", 0, 10))["total"] == 2


async def test_the_json_store_file_is_written_atomically_survives_a_restart_and_a_missing_file_is_an_empty_store():
    directory = tmp()
    first = JsonJobDefinitionStore(directory)
    await first.ready()
    assert await first.list() == []
    await first.insert(*record("j"))
    rec, ver = record("j", 2, 2, title="Two")
    await first.update(rec, 1, ver)
    assert os.listdir(os.path.join(directory, "jobs")) == ["definitions.json"]
    with open(os.path.join(directory, "jobs", "definitions.json"), encoding="utf-8") as f:
        file = json.load(f)
    assert len(file["definitions"]) == 1 and len(file["versions"]) == 2
    second = JsonJobDefinitionStore(directory)
    await second.ready()
    assert (await second.get("j"))["definition"]["title"] == "Two"
    assert (await second.list_versions("j", 0, 10))["total"] == 2
    assert second.file == os.path.join(directory, "jobs", "definitions.json")


async def test_a_json_file_that_is_not_json_fails_ready_with_its_path():
    directory = tmp()
    os.makedirs(os.path.join(directory, "jobs"))
    with open(os.path.join(directory, "jobs", "definitions.json"), "w", encoding="utf-8") as f:
        f.write("{ nope")
    store = JsonJobDefinitionStore(directory)
    with pytest.raises(RuntimeError, match=r"definitions\.json is not valid JSON"):
        await store.ready()
    assert os.path.exists(os.path.join(directory, "jobs", "definitions.json"))


async def test_the_sql_store_creates_its_tables_with_the_migration_source_qcli_jobs_and_survives_a_restart():
    db = sqlite3.connect(":memory:", check_same_thread=False)
    CLOSERS.append(db.close)
    first = SqlJobDefinitionStore(sqlite_connection(db))
    await first.ready()
    tables = [t[0] for t in db.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()]
    assert {"QcliJobDefinitions", "QcliJobDefinitionVersions"} <= set(tables)
    assert first.migration_source.name == "qcli-jobs"
    await first.insert(*record("j"))
    second = SqlJobDefinitionStore(sqlite_connection(db))
    await second.ready()
    assert (await second.get("j"))["name"] == "j"
