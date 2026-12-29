"""The messaging stores (memory, SQLite, and real databases when MESSAGING_TEST_PG / _MYSQL / _MSSQL are set)."""

from __future__ import annotations

import asyncio
import os
import secrets
import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest

from qodalis_server_databases import sqlite_connection
from qodalis_server_messaging.memory_store import MemoryMessagingStore
from qodalis_server_messaging.model import new_id
from qodalis_server_messaging.sql_store import SqlMessagingStore
from qodalis_server_messaging.store import MessageQuery

REAL_DIALECTS = {"postgres": "MESSAGING_TEST_PG", "mysql": "MESSAGING_TEST_MYSQL", "mssql": "MESSAGING_TEST_MSSQL"}
KINDS = ["memory", "sqlite"] + [k for k, var in REAL_DIALECTS.items() if os.environ.get(var)]
_PENDING: list[Any] = []
T0 = datetime(2026, 12, 14, 10, 0, 0, tzinfo=timezone.utc)


class LazyConnection:
    """A ``QdSqlConnection`` that opens its pool in the running loop (a test's own) on first use."""

    def __init__(self, dialect: str, url: str) -> None:
        self.dialect = dialect
        self.url = url
        self.opened: Any = None
        self.close: Any = None

    def session(self) -> Any:
        from contextlib import asynccontextmanager

        @asynccontextmanager
        async def run():
            if self.opened is None:
                from qodalis_server_databases.plugin import open_connection

                self.opened, self.close = await open_connection(self.dialect, self.url, "")
            async with self.opened.session() as db:
                yield db

        return run()


async def drop_pending() -> None:
    while _PENDING:
        connection, tables = _PENDING.pop()
        if connection.opened is not None:
            async with connection.opened.session() as db:
                for table in tables:
                    quoted = f"`{table}`" if db.dialect == "mysql" else f'"{table}"'
                    await db.exec(f"DROP TABLE IF EXISTS {quoted}")
            result = connection.close()
            if hasattr(result, "__await__"):
                await result


def make_store(kind: str) -> Any:
    if kind == "memory":
        return MemoryMessagingStore()
    if kind in REAL_DIALECTS:
        prefix = "T" + secrets.token_hex(4)
        connection = LazyConnection(kind, os.environ[REAL_DIALECTS[kind]])
        store = SqlMessagingStore(connection, table_prefix=prefix)
        _PENDING.append((connection, [*store.names.values(), f"{prefix}Migrations", f"{prefix}MigrationRuns"]))
        return store
    return SqlMessagingStore(sqlite_connection(sqlite3.connect(":memory:", check_same_thread=False)))


@pytest.fixture(params=KINDS)
async def store(request):
    s = make_store(request.param)
    await s.ready()
    return s


def msg(i: int = 0, **kw: Any) -> dict:
    created = kw.pop("createdAt", T0 + timedelta(seconds=i))
    m = {
        "id": new_id(), "channel": "email", "to": [f"user{i}@example.com"], "userId": None, "subject": f"Hello {i}", "text": "body", "html": None,
        "template": None, "data": None, "language": None, "category": "transactional", "tags": [], "priority": "normal", "sendAt": None,
        "idempotencyKey": None, "providerForced": None, "provider": None, "providerMessageId": None, "status": "queued", "attempts": 0,
        "providerAttempts": 0, "nextAttemptAt": None, "error": None, "createdAt": created, "updatedAt": created, "createdBy": "tester",
    }
    m.update(kw)
    return m


def ev(m: dict, status: str = "queued", at: Any = None, detail: Any = None) -> dict:
    return {"messageId": m["id"], "status": status, "at": at or m["createdAt"], "detail": detail}


async def add(store: Any, i: int = 0, **kw: Any) -> dict:
    m = msg(i, **kw)
    await store.insert_message(m, ev(m))
    return m


async def test_insert_get_roundtrip(store):
    m = msg(1, to=["A@Example.com", "b@example.com"], data={"x": [1, "é"]}, tags=["a", "b"], error="x" * 600, sendAt=T0 + timedelta(hours=1))
    await store.insert_message(m, ev(m, detail="first"))
    got = await store.get_message(m["id"])
    assert got["to"] == ["A@Example.com", "b@example.com"]
    assert got["data"] == {"x": [1, "é"]} and got["tags"] == ["a", "b"]
    assert got["sendAt"] == T0 + timedelta(hours=1) and got["createdAt"] == m["createdAt"]
    assert got["subject"] == "Hello 1" and got["provider"] is None and got["nextAttemptAt"] is None
    assert len(got["error"]) <= 600
    assert await store.get_message("nope") is None


async def test_events_in_order(store):
    m = await add(store, 1)
    m["status"] = "sending"
    await store.update_message(m, ev(m, "sending", T0 + timedelta(seconds=5)))
    m["status"] = "sent"
    m["provider"] = "smtp"
    m["providerMessageId"] = "abc"
    await store.update_message(m, ev(m, "sent", T0 + timedelta(seconds=9), "ok"))
    await store.update_message(m)
    events = await store.list_events(m["id"])
    assert [e["status"] for e in events] == ["queued", "sending", "sent"]
    assert events[2]["detail"] == "ok" and events[2]["at"] == T0 + timedelta(seconds=9)
    assert (await store.get_message(m["id"]))["status"] == "sent"


async def test_list_filters_and_paging(store):
    a = await add(store, 1, to=["alice@example.com"], tags=["promo", "x"], template="welcome")
    b = await add(store, 2, to=["bob@example.com"], channel="sms", status="sent")
    c = await add(store, 3, to=["Carol@Example.com", "alice@other.org"], tags=["promo"], status="failed")
    d = await add(store, 4, to=["dave@example.com"])
    async def ids(**kw):
        items, total = await store.list_messages(MessageQuery(**kw))
        return [m["id"] for m in items], total
    assert await ids() == ([d["id"], c["id"], b["id"], a["id"]], 4)
    assert (await ids(status="sent"))[0] == [b["id"]]
    assert (await ids(channel="sms"))[0] == [b["id"]]
    assert (await ids(to="ALICE"))[0] == [c["id"], a["id"]]
    assert (await ids(to="carol@"))[0] == [c["id"]]
    assert (await ids(template="welcome"))[0] == [a["id"]]
    assert (await ids(tag="promo"))[0] == [c["id"], a["id"]]
    assert (await ids(tag="pro"))[0] == []
    assert (await ids(since=T0 + timedelta(seconds=2), until=T0 + timedelta(seconds=3)))[0] == [c["id"], b["id"]]
    assert await ids(skip=1, take=2) == ([c["id"], b["id"]], 4)
    assert (await ids(to="100%_"))[0] == []


async def test_idempotency_key_is_unique_and_a_key_older_than_the_window_is_released(store):
    from qodalis_server_messaging.store import DuplicateIdempotencyKey

    old = await add(store, 0, idempotencyKey="k1", createdAt=T0 - timedelta(days=2))
    old2 = await add(store, 6, idempotencyKey="k1#2", createdAt=T0 - timedelta(days=2))
    recent = await add(store, 7, idempotencyKey="k1#3", createdAt=T0)
    with pytest.raises(DuplicateIdempotencyKey):
        await add(store, 1, idempotencyKey="k1")
    assert (await store.find_by_idempotency_key("k1", T0 - timedelta(days=3)))["id"] == old["id"]
    assert await store.find_by_idempotency_key("k1", T0 - timedelta(hours=24)) is None  # outside the window
    # The old message gives its key up (it, and the split ones), a recent one keeps its own
    assert await store.release_idempotency_keys("k1", T0 - timedelta(hours=24)) == 2
    assert (await store.get_message(old["id"]))["idempotencyKey"] is None and (await store.get_message(old2["id"]))["idempotencyKey"] is None
    assert (await store.get_message(recent["id"]))["idempotencyKey"] == "k1#3"
    first = await add(store, 2, idempotencyKey="k1")
    assert (await store.find_by_idempotency_key("k1", T0 - timedelta(hours=24)))["id"] == first["id"]
    with pytest.raises(DuplicateIdempotencyKey):
        await add(store, 3, idempotencyKey="k1")
    assert await store.find_by_idempotency_key("K1", T0 - timedelta(days=3)) is None  # case-sensitive
    await add(store, 4, idempotencyKey="K1")
    # Many messages without a key are fine, and a race of equal keys: exactly one wins
    for n in range(3):
        await add(store, 10 + n)
    results = await asyncio.gather(*[add(store, 20 + n, idempotencyKey="race") for n in range(6)], return_exceptions=True)
    assert len([r for r in results if isinstance(r, dict)]) == 1 and len([r for r in results if isinstance(r, DuplicateIdempotencyKey)]) == 5
    assert await store.find_by_idempotency_key("other", T0 - timedelta(days=3)) is None


async def test_list_due(store):
    now = T0 + timedelta(minutes=1)
    a = await add(store, 1)
    b = await add(store, 2, sendAt=T0 + timedelta(minutes=5))
    c = await add(store, 3, sendAt=T0, nextAttemptAt=T0 + timedelta(seconds=30))
    d = await add(store, 4, nextAttemptAt=now + timedelta(seconds=1))
    await add(store, 5, status="sent")
    await add(store, 6, status="sending")
    due = await store.list_due(now, 10)
    assert [m["id"] for m in due] == [a["id"], c["id"]]
    assert [m["id"] for m in await store.list_due(now, 1)] == [a["id"]]
    assert b["id"] not in [m["id"] for m in due] and d["id"] not in [m["id"] for m in due]


async def test_claim_one_winner(store):
    m = await add(store, 1)
    results = await asyncio.gather(*[store.claim(m["id"], T0 + timedelta(minutes=1)) for _ in range(5)])
    won = [r for r in results if r is not None]
    assert len(won) == 1
    assert won[0]["status"] == "sending" and won[0]["updatedAt"] == T0 + timedelta(minutes=1)
    assert (await store.get_message(m["id"]))["status"] == "sending"
    assert await store.claim(m["id"], T0 + timedelta(minutes=2)) is None
    assert await store.claim("missing", T0) is None


async def test_claim_respects_due_and_ignore_due(store):
    future = await add(store, 1, sendAt=T0 + timedelta(hours=1))
    retry = await add(store, 2, nextAttemptAt=T0 + timedelta(hours=1))
    for m in (future, retry):
        assert await store.claim(m["id"], T0 + timedelta(minutes=1)) is None
        assert (await store.get_message(m["id"]))["status"] == "queued"
    got = await store.claim(future["id"], T0 + timedelta(minutes=1), ignore_due=True)
    assert got is not None and got["status"] == "sending" and got["sendAt"] == T0 + timedelta(hours=1)
    assert await store.claim(retry["id"], T0 + timedelta(hours=2)) is not None
    done = await add(store, 3, status="sent")
    assert await store.claim(done["id"], T0, ignore_due=True) is None


async def test_requeue_stuck(store):
    old = await add(store, 1, status="sending", updatedAt=T0)
    fresh = await add(store, 2, status="sending", updatedAt=T0 + timedelta(minutes=9))
    sent = await add(store, 3, status="sent", updatedAt=T0)
    n = await store.requeue_stuck(T0 + timedelta(minutes=5), T0 + timedelta(minutes=10))
    assert n == 1
    got = await store.get_message(old["id"])
    assert got["status"] == "queued" and got["updatedAt"] == T0 + timedelta(minutes=10)
    assert (await store.get_message(fresh["id"]))["status"] == "sending"
    assert (await store.get_message(sent["id"]))["status"] == "sent"


async def test_count_recent(store):
    for i, status in enumerate(["queued", "sent", "suppressed", "rate_limited", "cancelled", "failed"]):
        await add(store, i, to=["Rate@Example.com"], status=status)
    await add(store, 10, to=["rate@example.com"], channel="sms")
    await add(store, 11, to=["other@example.com"])
    await add(store, 12, to=["rate@example.com"], createdAt=T0 - timedelta(hours=2))
    assert await store.count_recent("email", "RATE@example.com", T0 - timedelta(hours=1)) == 3
    assert await store.count_recent("email", "rate@example.com", T0 - timedelta(hours=3)) == 4
    assert await store.count_recent("sms", "rate@example.com", T0 - timedelta(hours=1)) == 1
    assert await store.count_recent("email", "nobody@example.com", T0 - timedelta(hours=1)) == 0


async def test_find_by_provider_message_id_case_sensitive(store):
    m = await add(store, 1, status="sent", provider="smtp", providerMessageId="AbC123")
    assert (await store.find_by_provider_message_id("smtp", "AbC123"))["id"] == m["id"]
    assert await store.find_by_provider_message_id("smtp", "abc123") is None
    assert await store.find_by_provider_message_id("other", "AbC123") is None


async def test_stats(store):
    await add(store, 1, status="sent", provider="smtp")
    await add(store, 2, status="sent", provider="smtp")
    await add(store, 3, status="delivered", provider="smtp")
    await add(store, 4, status="bounced", provider="resend")
    await add(store, 5, status="complained", provider="resend")
    await add(store, 6, status="failed", provider="resend")
    await add(store, 7, status="queued")
    await add(store, 8, status="sent", provider="smtp", createdAt=T0 - timedelta(days=5))
    stats = await store.stats(T0 - timedelta(days=1))
    assert stats["byStatus"] == {"sent": 2, "delivered": 1, "bounced": 1, "complained": 1, "failed": 1, "queued": 1}
    assert stats["byProvider"] == [
        {"provider": "resend", "sent": 0, "delivered": 0, "failed": 1, "bounced": 2},
        {"provider": "smtp", "sent": 2, "delivered": 1, "failed": 0, "bounced": 0},
    ]


async def test_delete_older_than(store):
    old_sent = await add(store, 1, status="sent", updatedAt=T0, to=["gone@example.com"])
    old_queued = await add(store, 2, status="queued", updatedAt=T0)
    old_sending = await add(store, 3, status="sending", updatedAt=T0)
    new_sent = await add(store, 4, status="sent", updatedAt=T0 + timedelta(days=1))
    assert await store.delete_older_than(T0 + timedelta(hours=1)) == 1
    assert await store.get_message(old_sent["id"]) is None
    assert await store.list_events(old_sent["id"]) == []
    assert await store.count_recent("email", "gone@example.com", T0 - timedelta(days=1)) == 0
    for m in (old_queued, old_sending, new_sent):
        assert await store.get_message(m["id"]) is not None
    assert len(await store.list_events(new_sent["id"])) == 1


async def test_templates_crud_case_sensitive(store):
    def tpl(key: str, **kw: Any) -> dict:
        t = {"key": key, "channel": "email", "language": "en", "subject": "S", "text": "T", "html": "<p>x</p>", "version": 1, "updatedAt": T0, "updatedBy": "u"}
        t.update(kw)
        return t
    await store.save_template(tpl("Welcome"))
    await store.save_template(tpl("welcome", text="lower"))
    await store.save_template(tpl("Welcome", language="de"))
    assert (await store.get_template("Welcome", "email", "en"))["text"] == "T"
    assert (await store.get_template("welcome", "email", "en"))["text"] == "lower"
    assert await store.get_template("WELCOME", "email", "en") is None
    await store.save_template(tpl("Welcome", version=2, text="T2", subject=None, html=None))
    got = await store.get_template("Welcome", "email", "en")
    assert got["version"] == 2 and got["text"] == "T2" and got["subject"] is None and got["html"] is None and got["updatedAt"] == T0
    assert len(await store.list_templates()) == 3
    assert await store.delete_template("Welcome", "email", "en") is True
    assert await store.delete_template("Welcome", "email", "en") is False
    assert await store.get_template("welcome", "email", "en") is not None
    assert len(await store.list_templates()) == 2


async def test_suppressions(store):
    def sup(channel: str, address: str, i: int, reason: str = "manual", detail: Any = None) -> dict:
        return {"channel": channel, "address": address, "reason": reason, "createdAt": T0 + timedelta(seconds=i), "detail": detail}
    assert await store.add_suppression(sup("email", "a@example.com", 1, "bounce", "first")) is True
    assert await store.add_suppression(sup("email", "a@example.com", 2, "manual", "second")) is False
    assert (await store.get_suppression("email", "a@example.com"))["detail"] == "first"
    assert await store.get_suppression("sms", "a@example.com") is None
    await store.add_suppression(sup("email", "b@example.com", 3))
    await store.add_suppression(sup("sms", "+4670000", 4))
    await store.add_suppression(sup("push", "TokenABC", 5))
    assert await store.add_suppression(sup("push", "tokenabc", 6)) is True
    items, total = await store.list_suppressions(None, None, 0, 10)
    assert total == 5 and items[0]["address"] == "tokenabc" and items[-1]["address"] == "a@example.com"
    items, total = await store.list_suppressions("email", None, 0, 10)
    assert [s["address"] for s in items] == ["b@example.com", "a@example.com"] and total == 2
    items, total = await store.list_suppressions(None, "EXAMPLE", 0, 10)
    assert total == 2
    items, total = await store.list_suppressions(None, None, 1, 2)
    assert total == 5 and len(items) == 2
    assert await store.remove_suppression("email", "a@example.com") is True
    assert await store.remove_suppression("email", "a@example.com") is False
    assert await store.get_suppression("push", "TokenABC") is not None


async def test_providers_crud(store):
    await store.save_provider({"id": "b", "type": "smtp", "channels": ["email"], "settings": {"host": "h", "port": 25}, "priority": 2, "enabled": True})
    await store.save_provider({"id": "a", "type": "resend", "channels": ["email", "sms"], "settings": {}, "priority": 1, "enabled": False})
    got = await store.list_providers()
    assert [p["id"] for p in got] == ["a", "b"]
    assert got[0]["enabled"] is False and got[0]["channels"] == ["email", "sms"] and got[1]["settings"] == {"host": "h", "port": 25}
    await store.save_provider({"id": "a", "type": "resend", "channels": ["email"], "settings": {"k": "v"}, "priority": 3, "enabled": True})
    got = await store.list_providers()
    assert [p["id"] for p in got] == ["b", "a"] and got[1]["enabled"] is True and got[1]["settings"] == {"k": "v"}
    assert await store.delete_provider("a") is True
    assert await store.delete_provider("a") is False
    assert [p["id"] for p in await store.list_providers()] == ["b"]


async def test_capture(store):
    def cap(i: int) -> dict:
        return {"id": new_id(), "messageId": f"m{i}", "channel": "email", "to": ["x@example.com"], "subject": f"s{i}", "text": "t", "html": None,
                "data": {"i": i} if i % 2 else None, "createdAt": T0 + timedelta(seconds=i)}
    for i in range(5):
        await store.add_capture(cap(i))
    items = await store.list_capture(3)
    assert [c["subject"] for c in items] == ["s4", "s3", "s2"]
    assert items[1]["data"] == {"i": 3} and items[0]["data"] is None and items[0]["to"] == ["x@example.com"]
    assert await store.delete_capture_older_than(T0 + timedelta(seconds=2)) == 2
    assert [c["subject"] for c in await store.list_capture(10)] == ["s4", "s3", "s2"]
    await store.clear_capture()
    assert await store.list_capture(10) == []


async def test_eight_concurrent_workers_claim_one_message_exactly_once_and_never_a_message_that_is_not_due(store):
    due = await add(store, 1)
    later = await add(store, 2, sendAt=T0 + timedelta(hours=1))
    retry_later = await add(store, 3, nextAttemptAt=T0 + timedelta(minutes=5))
    now = T0 + timedelta(minutes=1)
    results = await asyncio.gather(*[store.claim(due["id"], now) for _ in range(8)])
    assert [r["id"] for r in results if r is not None] == [due["id"]]
    assert (await store.get_message(due["id"]))["status"] == "sending"
    for m in (later, retry_later):
        assert all(r is None for r in await asyncio.gather(*[store.claim(m["id"], now) for _ in range(8)]))
        assert (await store.get_message(m["id"]))["status"] == "queued"
    # A cancel ignores the due time, and still only one of the racers wins
    wins = await asyncio.gather(*[store.claim(later["id"], now, ignore_due=True) for _ in range(8)])
    assert len([w for w in wins if w is not None]) == 1
