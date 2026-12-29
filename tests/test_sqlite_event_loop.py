"""SQLite statements of the databases plugin's connection run on their own thread: a slow statement does not stall the event loop, for
every plugin that keeps data there (here the connection itself and the messaging store)."""

from __future__ import annotations

import asyncio
import sqlite3
import time
from datetime import datetime, timezone

from qodalis_server_databases import sqlite_connection


class SlowSqlite(sqlite3.Connection):
    """A connection whose statements take 200 ms of blocking driver time once ``slow`` is set."""

    slow = False

    def execute(self, *args, **kwargs):
        if self.slow:
            time.sleep(0.2)
        return super().execute(*args, **kwargs)


async def max_gap_during(work) -> float:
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
    began = time.monotonic()
    await work()
    assert time.monotonic() - began >= 0.2  # the statements really were slow
    stop.set()
    await task
    assert len(gaps) > 5
    return max(gaps)


async def test_a_slow_statement_does_not_stall_the_event_loop():
    db = sqlite3.connect(":memory:", check_same_thread=False, factory=SlowSqlite)
    connection = sqlite_connection(db)
    async with connection.session() as session:
        await session.exec("CREATE TABLE t (a INTEGER)")
        db.slow = True

        async def work():
            await session.exec("INSERT INTO t VALUES (1)")
            assert await session.query("SELECT a FROM t WHERE a = ?", [1]) == [{"a": 1}]

        assert await max_gap_during(work) < 0.05
    db.close()


async def test_a_connection_opened_for_one_thread_still_works_on_the_loop_and_says_so_once_at_debug(caplog):
    import logging

    caplog.set_level(logging.DEBUG, logger="qodalis_server.databases")
    db = sqlite3.connect(":memory:")
    connection = sqlite_connection(db)
    async with connection.session() as session:
        await session.exec("CREATE TABLE t (a INTEGER); INSERT INTO t VALUES (7)")
        assert await session.query("SELECT a FROM t") == [{"a": 7}]
        assert await session.query("SELECT a FROM t") == [{"a": 7}]
    db.close()
    assert len([r for r in caplog.records if "run on the event loop" in r.getMessage()]) == 1


async def test_the_messaging_store_does_not_stall_the_event_loop_either():
    from qodalis_server_messaging.sql_store import SqlMessagingStore

    db = sqlite3.connect(":memory:", check_same_thread=False, factory=SlowSqlite)
    store = SqlMessagingStore(sqlite_connection(db))
    await store.ready()
    db.slow = True

    async def work():
        assert await store.get_message("nope") is None
        assert await store.list_due(datetime.now(timezone.utc), 5) == []

    assert await max_gap_during(work) < 0.05
    db.close()
