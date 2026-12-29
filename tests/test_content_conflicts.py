"""A lost race on a write outside a transaction is a 409 (unique, primary key, deadlock, serialization)."""

from __future__ import annotations

import pytest

from qodalis_server_content import ContentError
from qodalis_server_content.sql_store import SqlContentStore, _conflict_as_409


@pytest.mark.parametrize("text", ["UNIQUE constraint failed", "duplicate key value violates", "Violation of PRIMARY KEY constraint",
                                  "Deadlock found when trying to get lock", "could not serialize access", "Transaction was deadlocked"])
async def test_conflict_errors_become_409(text):
    async def write():
        raise RuntimeError(text)

    with pytest.raises(ContentError) as err:
        await _conflict_as_409(write)()
    assert err.value.status == 409


async def test_other_errors_pass_through_and_the_store_writes_are_wrapped():
    async def write():
        raise RuntimeError("connection reset")

    with pytest.raises(RuntimeError):
        await _conflict_as_409(write)()
    for name in ("set_comment_count", "delete_source", "save_source", "add_revision", "update_comment"):
        assert hasattr(getattr(SqlContentStore, name), "__wrapped__"), name


async def test_a_deadlock_is_retried_once_then_becomes_409_and_unique_violations_are_not_retried():
    calls = []

    async def deadlocked():
        calls.append(1)
        raise RuntimeError("Deadlock found when trying to get lock")

    with pytest.raises(ContentError) as err:
        await _conflict_as_409(deadlocked)()
    assert err.value.status == 409 and len(calls) == 2
    calls.clear()

    async def flaky():
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("could not serialize access")
        return "ok"

    assert await _conflict_as_409(flaky)() == "ok" and len(calls) == 2
    calls.clear()

    async def unique():
        calls.append(1)
        raise RuntimeError("UNIQUE constraint failed")

    with pytest.raises(ContentError):
        await _conflict_as_409(unique)()
    assert len(calls) == 1


async def test_transactions_retry_a_deadlock_once():
    import sqlite3

    from qodalis_server_databases import sqlite_connection

    store = SqlContentStore(sqlite_connection(sqlite3.connect(":memory:", check_same_thread=False)))
    await store.ready()
    calls = []

    async def work(db):
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("deadlock victim")
        return "done"

    assert await store._tx(work) == "done" and len(calls) == 2
    calls.clear()

    async def always(db):
        calls.append(1)
        raise RuntimeError("deadlock victim")

    with pytest.raises(ContentError) as err:
        await store._tx(always)
    assert err.value.status == 409 and len(calls) == 2
