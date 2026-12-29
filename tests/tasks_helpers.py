"""Helpers of the tasks tests (Node: tasks-test-helpers.ts): the stores (memory, SQLite, PostgreSQL), a connection that records its statements and
small builders of records.  Records are the plain dicts of ``qodalis_server_tasks.model``."""

from __future__ import annotations

import os
import sqlite3
import uuid as _uuid
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from typing import Any, Awaitable, Callable, Optional

import pytest

from qodalis_server_databases import sqlite_connection
from qodalis_server_tasks.memory_store import MemoryTasksStore
from qodalis_server_tasks.store import PageRequest

T0 = datetime(2026, 12, 26, 10, 0, 0, tzinfo=timezone.utc)
PG = os.environ.get("QD_TEST_POSTGRES")
#: The stores every contract test runs against; the SQL ones are skipped while ``sql_store`` cannot be imported.
MYSQL = os.environ.get("QD_TEST_MYSQL")
MSSQL = os.environ.get("QD_TEST_MSSQL")
KINDS = ["memory", "sqlite"] + (["postgres"] if PG else []) + (["mysql"] if MYSQL else []) + (["mssql"] if MSSQL else [])
_REAL = {"postgres": PG, "mysql": MYSQL, "mssql": MSSQL}


def at(seconds: int) -> str:
    moment = T0 + timedelta(seconds=seconds)
    return moment.strftime("%Y-%m-%dT%H:%M:%S.") + f"{moment.microsecond // 1000:03d}Z"


def paging(page: int = 1, size: int = 20) -> PageRequest:
    return PageRequest.of(page, size)


def uuid() -> str:
    return str(_uuid.uuid4())


def ids(rows: list[dict[str, Any]]) -> list[str]:
    return [r["id"] for r in rows]


def sql_store_class() -> Any:
    """``SqlTasksStore``, or skips the test while ``qodalis_server_tasks.sql_store`` does not exist."""
    try:
        from qodalis_server_tasks.sql_store import SqlTasksStore
    except ImportError:
        pytest.skip("qodalis_server_tasks.sql_store is not written yet")
    return SqlTasksStore


# ---------------------------------------------------------------------------------------------------------------- connections

_ADAPTERS: dict = {}


def sqlite_adapter(db: sqlite3.Connection) -> Any:
    """``sqlite_connection(db)``, remembered so that :func:`close_db` can wait for the statements that still run on its thread."""
    adapter = _ADAPTERS[id(db)] = sqlite_connection(db)
    return adapter


async def close_db(db: sqlite3.Connection) -> None:
    """Closes a connection made with :func:`sqlite_adapter` after its statements finished (``sqlite3`` crashes the process when a
    connection is closed while a statement runs on another thread)."""
    adapter = _ADAPTERS.pop(id(db), None)
    if adapter is not None:
        await adapter.drain()
    db.close()


class Recording:
    """A ``QdSqlConnection`` that records every statement a store sends."""

    def __init__(self, inner: Any) -> None:
        self.inner = inner
        self.dialect = inner.dialect
        self.database = getattr(inner, "database", None)
        self.statements: list[str] = []

    def session(self) -> Any:
        owner = self

        @asynccontextmanager
        async def wrap() -> Any:
            async with owner.inner.session() as session:
                yield _RecordingSession(owner, session)

        return wrap()


class _RecordingSession:
    def __init__(self, owner: Recording, session: Any) -> None:
        self.owner = owner
        self.session = session
        self.dialect = session.dialect

    async def query(self, sql: str, params: Any = (), *args: Any, **kwargs: Any) -> list:
        self.owner.statements.append(sql)
        return await self.session.query(sql, params, *args, **kwargs)

    async def exec(self, script: str) -> None:
        self.owner.statements.append(script)
        await self.session.exec(script)


class TestStore:
    __test__ = False

    def __init__(self, store: Any, statements: list[str], close: Callable[[], Awaitable[None]], db: Optional[sqlite3.Connection] = None) -> None:
        self.store = store
        self.statements = statements
        self.close = close
        self.db = db


async def open_store(kind: str) -> TestStore:
    """A ready store of the kind: ``memory``, ``sqlite`` (in memory, recording its statements) or ``postgres`` (needs ``QD_TEST_POSTGRES``)."""
    if kind == "memory":
        async def nothing() -> None:
            return None

        return TestStore(MemoryTasksStore(), [], nothing)
    cls = sql_store_class()
    if kind == "sqlite":
        db = sqlite3.connect(":memory:", check_same_thread=False)
        rec = Recording(sqlite_adapter(db))
        store = cls(rec)
        await store.ready()

        async def close_sqlite() -> None:
            await close_db(db)

        return TestStore(store, rec.statements, close_sqlite, db)
    from qodalis_server_databases.plugin import open_connection  # needs a real database (QD_TEST_POSTGRES / _MYSQL / _MSSQL)

    prefix = f"T{os.urandom(3).hex()}"
    connection, close = await open_connection(kind, _REAL[kind], "")
    store = cls(connection, table_prefix=prefix)
    await store.ready()
    listing = {
        "postgres": ("SELECT table_name AS t FROM information_schema.tables WHERE table_schema = current_schema() AND table_name LIKE ?", '"{}"', " CASCADE"),
        "mysql": ("SELECT table_name AS t FROM information_schema.tables WHERE table_schema = DATABASE() AND table_name LIKE ?", "`{}`", ""),
        "mssql": ("SELECT name AS t FROM sys.tables WHERE name LIKE ?", "[{}]", ""),
    }[kind]

    async def close_real() -> None:
        async with connection.session() as session:
            names = [row["t"] for row in await session.query(listing[0], (f"{prefix}%",))]
            # Children first is not known: drop foreign keys' tables in any order by retrying
            for _ in range(len(names) + 1):
                left = []
                for name in names:
                    try:
                        await session.exec(f"DROP TABLE IF EXISTS {listing[1].format(name)}{listing[2]}")
                    except Exception:
                        left.append(name)
                names = left
                if not names:
                    break
        result = close()
        if hasattr(result, "__await__"):
            await result

    return TestStore(store, [], close_real)


# ---------------------------------------------------------------------------------------------------------------- records


def project(**over: Any) -> dict[str, Any]:
    base = {
        "id": uuid(), "key": "RB", "name": "RateBell", "description": "", "private": False, "archivedAt": None, "nextNumber": 1, "version": 1,
        "createdAt": at(0), "updatedAt": at(0),
    }
    base.update(over)
    return base


def statuses(project_id: str) -> list[dict[str, Any]]:
    names = [("Backlog", "todo"), ("To do", "todo"), ("In progress", "active"), ("Done", "done")]
    return [{"id": uuid(), "projectId": project_id, "name": n, "category": c, "position": i, "color": None} for i, (n, c) in enumerate(names)]


class Seed:
    def __init__(self, project: dict[str, Any], statuses: list[dict[str, Any]]) -> None:
        self.project = project
        self.statuses = statuses


async def seed(store: Any, over: Optional[dict[str, Any]] = None, members: Optional[list[dict[str, Any]]] = None) -> Seed:
    """A project with the four statuses of :func:`statuses`; ``members`` have no ``projectId`` yet."""
    p = project(**(over or {}))
    s = statuses(p["id"])
    await store.create_project(p, s, [{**m, "projectId": p["id"]} for m in members or []])
    return Seed(p, s)


_seq = [0]


def new_task(project_id: str, status_id: str, **over: Any) -> dict[str, Any]:
    _seq[0] += 1
    base = {
        "id": over.get("id") or uuid(), "projectId": project_id, "statusId": status_id, "title": f"Task {_seq[0]}", "description": "", "priority": "none",
        "reporterId": None, "parentId": None, "dueAt": None, "startAt": None, "rank": "V", "completedAt": None, "source": None, "sourceRef": None,
        "createdAt": at(_seq[0]), "assignees": [], "labels": [], "activity": [], "watchers": [], "mentions": [],
    }
    base.update(over)
    return base


def change(**over: Any) -> dict[str, Any]:
    """A task change that writes nothing but the version, to be overridden."""
    base = {"set": {}, "activity": [], "watchers": [], "mentions": [], "now": at(2)}
    base.update(over)
    return base


def activity(task_id: str, kind: str = "changed", seconds: int = 2, **over: Any) -> dict[str, Any]:
    base = {"id": uuid(), "taskId": task_id, "actorId": "u1", "at": at(seconds), "kind": kind, "field": None, "from": None, "to": None}
    base.update(over)
    return base


def mention(task_id: str, user_id: str, seconds: int = 2, by: str = "u1", comment_id: Optional[str] = None) -> dict[str, Any]:
    return {"id": uuid(), "taskId": task_id, "commentId": comment_id, "userId": user_id, "byId": by, "at": at(seconds), "readAt": None}
