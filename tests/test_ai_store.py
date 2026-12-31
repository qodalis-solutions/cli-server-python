"""The AI stores: one suite against the memory store and the SQL store (SQLite).  Ported from Node ``ai-store.test.ts``."""

from __future__ import annotations

import sqlite3
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest

from qodalis_server_abstractions import QdTableNameOptions, qd_table_name
from qodalis_server_ai.memory_store import MemoryAiStore
from qodalis_server_ai.sql_store import AI_TABLES, SqlAiStore
from qodalis_server_ai.store import PageRequest
from qodalis_server_databases import sqlite_connection

T0 = datetime(2026, 12, 30, 10, 0, 0, tzinfo=timezone.utc)


def at(seconds: int) -> str:
    return (T0 + timedelta(seconds=seconds)).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def paging(page: int = 1, size: int = 20) -> PageRequest:
    return PageRequest.of(page, size)


def conversation(**over: Any) -> dict[str, Any]:
    return {
        "id": str(uuid.uuid4()), "userId": "u1", "userName": "Ana", "title": "Hello", "status": "idle", "auth": {"userId": "u1"}, "providerType": "test", "model": "test-model",
        "grants": [], "loadedTools": [], "lastSeq": 0, "tokens": {"input": 0, "output": 0, "cacheRead": 0, "cacheWrite": 0}, "createdAt": at(0), "updatedAt": at(0), **over,
    }


def message(conversation_id: str, **over: Any) -> dict[str, Any]:
    return {"id": str(uuid.uuid4()), "conversationId": conversation_id, "role": "user", "parts": [{"kind": "text", "text": "hi"}], "createdAt": at(1), **over}


def approval(conversation_id: str, **over: Any) -> dict[str, Any]:
    return {"id": str(uuid.uuid4()), "conversationId": conversation_id, "callId": "c1", "tool": "files_write", "args": {"path": "/a"}, "argsHash": "h", "class": "change", "status": "pending", **over}


@pytest.fixture(params=["memory", "sql"])
async def store(request: Any):
    if request.param == "memory":
        yield MemoryAiStore()
        return
    db = sqlite3.connect(":memory:", check_same_thread=False)
    connection = sqlite_connection(db)
    sql = SqlAiStore(connection)
    await sql.ready()
    sql.db = db  # type: ignore[attr-defined]
    yield sql
    await connection.drain()
    db.close()


def pick(items: list[dict[str, Any]], *keys: str) -> list[list[Any]]:
    return [[i[k] for k in keys] for i in items]


async def test_numbers_events_one_two_three_per_conversation_and_reads_the_ones_after_a_number_in_order(store: Any) -> None:
    a, b = conversation(), conversation()
    await store.conversations.create(a)
    await store.conversations.create(b)
    assert await store.events.append(a["id"], "text", {"delta": "x"}) == 1
    assert await store.events.append(a["id"], "text", {"delta": "y"}) == 2
    assert await store.events.append(a["id"], "end", {"reason": "stop"}) == 3
    assert await store.events.append(b["id"], "text", {}) == 1
    after = await store.events.after(a["id"], 1, 10)
    assert pick(after, "seq", "type", "data") == [[2, "text", {"delta": "y"}], [3, "end", {"reason": "stop"}]]
    assert [e["seq"] for e in await store.events.after(a["id"], 0, 2)] == [1, 2]
    assert (await store.conversations.get(a["id"]))["lastSeq"] == 3
    future = (datetime.now(timezone.utc) + timedelta(seconds=60)).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    assert await store.events.prune(future) == 4
    assert await store.events.after(a["id"], 0, 10) == []
    assert await store.events.append(a["id"], "text", {}) == 4


async def test_update_with_an_expectation_that_does_not_match_changes_nothing_and_answers_false(store: Any) -> None:
    c = conversation()
    await store.conversations.create(c)
    assert await store.conversations.update(c["id"], {"status": "running", "ownerId": "o1", "leaseUntil": at(60)}, {"status": "idle"}) is True
    assert await store.conversations.update(c["id"], {"title": "Changed", "status": "idle"}, {"status": "idle"}) is False
    got = await store.conversations.get(c["id"])
    assert (got["title"], got["status"], got["ownerId"], got["leaseUntil"]) == ("Hello", "running", "o1", at(60))
    tokens = {"input": 5, "output": 6, "cacheRead": 1, "cacheWrite": 2}
    assert await store.conversations.update(c["id"], {"ownerId": None, "leaseUntil": None, "status": "idle", "grants": ["a"], "tokens": tokens}) is True
    after = await store.conversations.get(c["id"])
    assert (after["status"], after["grants"], after["tokens"]) == ("idle", ["a"], tokens)
    assert "ownerId" not in after
    assert await store.conversations.update("missing", {"title": "x"}) is False


async def test_update_can_require_the_owner_too(store: Any) -> None:
    c = conversation()
    await store.conversations.create(c)
    assert await store.conversations.update(c["id"], {"leaseUntil": at(5)}, {"status": "idle", "ownerId": "A"}) is False
    assert await store.conversations.update(c["id"], {"status": "running", "ownerId": "B", "leaseUntil": at(60)}, {"status": "idle", "ownerId": None}) is True
    assert await store.conversations.update(c["id"], {"leaseUntil": at(120), "ownerId": "A"}, {"status": "running", "ownerId": "A"}) is False
    got = await store.conversations.get(c["id"])
    assert (got["status"], got["ownerId"], got["leaseUntil"]) == ("running", "B", at(60))
    assert await store.conversations.update(c["id"], {"title": "x"}, {"ownerId": None}) is False
    assert await store.conversations.update(c["id"], {"leaseUntil": at(120)}, {"ownerId": "B"}) is True
    assert (await store.conversations.get(c["id"]))["leaseUntil"] == at(120)


async def test_decides_an_approval_once_true_then_false(store: Any) -> None:
    c = conversation()
    await store.conversations.create(c)
    ap = approval(c["id"], preview=[{"type": "text", "text": "p"}])
    await store.approvals.create(ap)
    got = await store.approvals.get(ap["id"])
    assert (got["status"], got["args"], got["preview"]) == ("pending", {"path": "/a"}, [{"type": "text", "text": "p"}])
    assert pick(await store.approvals.list(c["id"]), "id", "status") == [[ap["id"], "pending"]]
    assert [a["id"] for a in await store.approvals.pending(c["id"])] == [ap["id"]]
    assert await store.approvals.decide(ap["id"], {"status": "approved", "scope": "once", "decidedBy": "u2", "decidedAt": at(5)}) is True
    assert await store.approvals.decide(ap["id"], {"status": "denied", "decidedBy": "u3", "decidedAt": at(6)}) is False
    got = await store.approvals.get(ap["id"])
    assert (got["status"], got["scope"], got["decidedBy"], got["decidedAt"]) == ("approved", "once", "u2", at(5))
    assert await store.approvals.pending(c["id"]) == []
    reclassed = approval(c["id"], callId="c9")
    await store.approvals.create(reclassed)
    await store.approvals.decide(reclassed["id"], {"status": "approved", "decidedBy": "u2", "decidedAt": at(7), "class": "destructive", "args": {"path": "/b"}, "argsHash": "h2"})
    got = await store.approvals.get(reclassed["id"])
    assert (got["class"], got["args"], got["argsHash"]) == ("destructive", {"path": "/b"}, "h2")
    other = approval(c["id"], callId="c2")
    await store.approvals.create(other)
    assert await store.approvals.expire(c["id"]) == 1
    assert (await store.approvals.get(other["id"]))["status"] == "expired"
    assert sorted(a["status"] for a in await store.approvals.list(c["id"])) == ["approved", "approved", "expired"]
    assert await store.approvals.expire_approved(c["id"], []) == 0
    assert await store.approvals.expire_approved(c["id"], ["c9", "nope"]) == 1
    assert (await store.approvals.get(reclassed["id"]))["status"] == "expired"
    assert (await store.approvals.get(ap["id"]))["status"] == "approved"


async def test_delete_for_user_removes_conversations_messages_approvals_and_events_and_keeps_usage_rows(store: Any) -> None:
    mine, other = conversation(userId="gone"), conversation(userId="stays")
    for c in (mine, other):
        await store.conversations.create(c)
        await store.messages.append(message(c["id"]))
        await store.approvals.create(approval(c["id"]))
        await store.events.append(c["id"], "text", {})
        await store.usage.add({"userId": c["userId"], "conversationId": c["id"], "purpose": "assistant", "providerType": "test", "model": "m", "input": 10, "output": 5, "cacheRead": 0, "cacheWrite": 0, "at": at(2)})
    assert await store.conversations.delete_for_user("gone") == 1
    assert await store.conversations.get(mine["id"]) is None
    assert await store.messages.all(mine["id"]) == []
    assert await store.approvals.pending(mine["id"]) == []
    assert await store.events.after(mine["id"], 0, 10) == []
    assert await store.usage.sum_billable("gone", at(0), at(100)) == 15
    assert await store.conversations.get(other["id"]) is not None
    assert len(await store.messages.all(other["id"])) == 1
    assert len(await store.events.after(other["id"], 0, 10)) == 1


async def test_sums_billable_tokens_as_input_output_cache_write_and_a_tenth_of_cache_read(store: Any) -> None:
    async def row(user: str, secs: int, i: int, o: int, cr: int, cw: int) -> None:
        await store.usage.add({"userId": user, "purpose": "assistant", "providerType": "test", "model": "m", "input": i, "output": o, "cacheRead": cr, "cacheWrite": cw, "at": at(secs)})

    await row("u1", 0, 100, 50, 25, 10)  # 100 + 50 + 10 + 3
    await row("u1", 10, 1, 1, 1, 0)  # 3
    await row("u2", 20, 7, 3, 0, 0)  # 10
    assert await store.usage.sum_billable("u1", at(0), at(100)) == 166
    assert await store.usage.sum_billable(None, at(0), at(100)) == 176
    assert await store.usage.sum_billable("u1", at(1), at(100)) == 3
    assert await store.usage.sum_billable("u1", at(0), at(10)) == 163
    assert await store.usage.sum_billable("nobody", at(0), at(100)) == 0
    assert await store.usage.by_day("u1", at(0), at(100)) == [{"day": "2026-12-30", "input": 101, "output": 51, "cacheRead": 26, "cacheWrite": 10, "billable": 166, "cost": None}]
    await store.usage.add({"userId": "u1", "purpose": "title", "providerType": "test", "model": "other", "input": 2, "output": 2, "cacheRead": 0, "cacheWrite": 0, "at": at(30)})
    assert await store.usage.by_day_model("u1", at(0), at(100)) == [
        {"day": "2026-12-30", "model": "m", "input": 101, "output": 51, "cacheRead": 26, "cacheWrite": 10, "billable": 166, "cost": None},
        {"day": "2026-12-30", "model": "other", "input": 2, "output": 2, "cacheRead": 0, "cacheWrite": 0, "billable": 4, "cost": None},
    ]
    assert pick(await store.usage.by_day_model(None, at(0), at(100)), "model", "billable") == [["m", 176], ["other", 4]]
    users = await store.usage.by_user(at(0), at(100), paging(1, 1))
    assert users["total"] == 2
    assert users["items"] == [{"userId": "u1", "input": 103, "output": 53, "cacheRead": 26, "cacheWrite": 10, "billable": 170, "cost": None}]
    assert [u["userId"] for u in (await store.usage.by_user(at(0), at(100), paging(2, 1)))["items"]] == ["u2"]


async def test_pages_conversations_of_one_person_newest_first_with_a_title_search_and_messages_by_index(store: Any) -> None:
    for i in range(5):
        await store.conversations.create(conversation(id=f"c{i}", title=f"Odd {i}" if i % 2 else f"Even {i}", updatedAt=at(i)))
    await store.conversations.create(conversation(id="x", userId="u2"))
    first = await store.conversations.list("u1", paging(1, 2))
    assert first["total"] == 5
    assert [c["id"] for c in first["items"]] == ["c4", "c3"]
    assert [c["id"] for c in (await store.conversations.list("u1", paging(3, 2)))["items"]] == ["c0"]
    assert (await store.conversations.list("u1", paging(), "odd"))["total"] == 2
    made = [await store.messages.append(message("c0", createdAt=at(i), parts=[{"kind": "text", "text": f"m{i}"}])) for i in range(3)]
    assert [m["index"] for m in made] == [0, 1, 2]
    page = await store.messages.list("c0", paging(2, 2))
    assert page["total"] == 3 and [m["index"] for m in page["items"]] == [2]
    tool = await store.messages.append(message("c0", role="tool", parts=[], result={"callId": "k", "text": "out", "isError": False, "truncated": True, "structured": {"a": 1}},
                                               providerData={"type": "test", "data": [1]}, context={"page": "x"}))
    assert (await store.messages.all("c0"))[-1] == tool
    assert tool["index"] == 3 and tool["result"]["truncated"] is True and tool["providerData"] == {"type": "test", "data": [1]} and tool["context"] == {"page": "x"}


async def test_finds_the_conversations_to_take_over_and_deletes_the_old_ones(store: Any) -> None:
    await store.conversations.create(conversation(id="dead", status="running", ownerId="o", leaseUntil=at(10)))
    await store.conversations.create(conversation(id="alive", status="running", ownerId="o", leaseUntil=at(100)))
    await store.conversations.create(conversation(id="restart", status="restarting", leaseUntil=at(5)))
    await store.conversations.create(conversation(id="idle", status="idle", leaseUntil=at(5)))
    assert sorted(c["id"] for c in await store.conversations.take_over_candidates(at(50))) == ["dead", "restart"]
    await store.conversations.update("idle", {"updatedAt": at(-1000)})
    await store.conversations.update("dead", {"updatedAt": at(-1000)})
    await store.messages.append(message("idle"))
    assert await store.conversations.delete_older_than(at(0)) == 1
    assert await store.conversations.get("idle") is None
    assert await store.messages.all("idle") == []
    assert await store.conversations.get("dead") is not None
    assert await store.conversations.delete("alive") is True
    assert await store.conversations.delete("alive") is False


async def test_the_tables_are_named_qd_ai_conversations_messages_approvals_events_and_usage() -> None:
    assert [qd_table_name(f"Ai{b}", QdTableNameOptions()) for b in AI_TABLES] == ["QdAiConversations", "QdAiMessages", "QdAiApprovals", "QdAiEvents", "QdAiUsage"]
    db = sqlite3.connect(":memory:", check_same_thread=False)
    connection = sqlite_connection(db)
    sql = SqlAiStore(connection)
    await sql.ready()
    names = [r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type = 'table'")]
    for n in ("QdAiConversations", "QdAiMessages", "QdAiApprovals", "QdAiEvents", "QdAiUsage"):
        assert n in names
    columns = {r[1] for r in db.execute('PRAGMA table_info("QdAiConversations")')}
    assert {"Id", "UserId", "OwnerId", "LeaseUntil", "Grants", "LoadedTools", "SummaryUpTo", "LastSeq", "InputTokens", "CacheWriteTokens"} <= columns
    await connection.drain()
    db.close()
