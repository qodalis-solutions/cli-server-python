"""Ownership of a running conversation (spec 4.3): the lease, take-over after a crash, the graceful restart, a stop that reaches the owning copy.
Ported from Node ``ai-takeover.test.ts``; one injected clock for every copy of a server."""

from __future__ import annotations

import asyncio
import random
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

import pytest

from qodalis_server_ai.identity import AiIdentity
from qodalis_server_ai.lease import EVENTS_KEPT_MS, LEASE_MS, RENEW_MS, SCAN_MS
from qodalis_server_ai.memory_store import MemoryAiStore
from qodalis_server_ai.testing import scripted_provider

from .ai_helpers import END_CALLS, END_STOP, Harness, TestBus, call, custom_provider, failure, message, sentences, text, tool_results

SENTENCES = sentences()


class Clock:
    def __init__(self) -> None:
        self.t = datetime.now(timezone.utc)

    def now(self) -> datetime:
        return self.t

    def advance(self, ms: float) -> None:
        self.t += timedelta(milliseconds=ms)

    def iso(self, offset_ms: float = 0) -> str:
        return (self.t + timedelta(milliseconds=offset_ms)).isoformat(timespec="milliseconds").replace("+00:00", "Z")


class Copies:
    """Two copies of a server over one store, one model and one clock."""

    def __init__(self, options: dict[str, Any]) -> None:
        self.options = options
        self.store = MemoryAiStore()
        self.c = Clock()
        self.provider = options.get("provider") or scripted_provider(options.get("script") or [])
        self.made: list[Harness] = []

    def make(self, owner_id: str, **over: Any) -> Harness:
        rest = {k: v for k, v in self.options.items() if k not in ("script", "provider")}
        h = Harness(**{"store": self.store, "now": self.c.now, "provider": self.provider, "lease": {"ownerId": owner_id}, "shutdown_grace_ms": 30, **rest, **over})
        self.made.append(h)
        return h


@pytest.fixture
async def copies():
    made: list[Copies] = []

    def build(**options: Any) -> Copies:
        c = Copies(options)
        made.append(c)
        return c

    yield build
    for c in made:
        for h in c.made:
            await h.dispose()


async def crashed(store: MemoryAiStore, over: dict[str, Any], calls: Optional[list[str]] = None, auth: Any = None) -> dict[str, Any]:
    """A conversation as a dead copy left it: an assistant message with open calls."""
    calls = ["c1"] if calls is None else calls
    now = datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    c = {"id": f"conv-{random.randrange(10**9)}", "userId": "u1", "userName": "Ann", "title": "", "status": "running", "auth": auth or {}, "providerType": "test", "model": "test-model",
         "grants": [], "loadedTools": [], "lastSeq": 0, "tokens": {"input": 0, "output": 0, "cacheRead": 0, "cacheWrite": 0}, "createdAt": now, "updatedAt": now, **over}
    await store.conversations.create(c)
    await store.messages.append({"id": f"{c['id']}-u", "conversationId": c["id"], "role": "user", "parts": [{"kind": "text", "text": "go"}], "createdAt": now})
    await store.messages.append({"id": f"{c['id']}-a", "conversationId": c["id"], "role": "assistant", "parts": [{"kind": "tool-call", "callId": i, "name": "t_slow", "args": {}} for i in calls], "createdAt": now})
    return c


def approval(id_: str, conv: str, call_id: str, **over: Any) -> dict[str, Any]:
    return {"id": id_, "conversationId": conv, "callId": call_id, "tool": "t_change", "args": {"v": "1"}, "argsHash": "h", "class": "change", "status": "pending", **over}


# ---- the lease ------------------------------------------------------------------------------------------------------------------------------------


def test_the_lease_is_60_seconds_renewed_every_15_looked_at_once_a_minute() -> None:
    assert [LEASE_MS, RENEW_MS, SCAN_MS] == [60_000, 15_000, 60_000]


async def test_a_run_writes_its_owner_and_a_lease_of_60_seconds_renews_it_and_lets_go_when_the_turn_ends(copies: Any) -> None:
    cp = copies(script=[[call("c1", "t_slow"), END_CALLS]])
    a = cp.make("A")
    conv = await a.conversation()
    await a.runner.send(conv["id"], a.caller, message("go"))
    await a.log.slow_started.wait()
    first = await a.store.conversations.get(conv["id"])
    assert (first["status"], first["ownerId"], first["leaseUntil"]) == ("running", "A", cp.c.iso(LEASE_MS))
    cp.c.advance(RENEW_MS)
    await a.lease.renew_all()
    assert (await a.store.conversations.get(conv["id"]))["leaseUntil"] == cp.c.iso(LEASE_MS)
    await a.runner.stop(conv["id"])
    after = await a.store.conversations.get(conv["id"])
    assert after["status"] == "idle" and after.get("ownerId") is None
    # Nothing renews it any more
    cp.c.advance(RENEW_MS)
    await a.lease.renew_all()
    assert (await a.store.conversations.get(conv["id"])).get("leaseUntil") is None


async def test_a_copy_whose_lease_passed_to_another_stops_without_writing_over_the_new_owner(copies: Any) -> None:
    cp = copies(script=[[call("c1", "t_slow"), END_CALLS]])
    a = cp.make("A")
    conv = await a.conversation()
    await a.runner.send(conv["id"], a.caller, message("go"))
    await a.log.slow_started.wait()
    # Another copy took the conversation over while A was stalled
    await cp.store.conversations.update(conv["id"], {"ownerId": "B", "status": "interrupted"})
    events = len(await a.events(conv["id"]))
    await a.lease.renew_all()
    await a.runner.idle(conv["id"])
    got = await cp.store.conversations.get(conv["id"])
    assert (got["ownerId"], got["status"]) == ("B", "interrupted")
    assert len(await a.events(conv["id"])) == events
    assert await tool_results(a, conv["id"]) == []


async def test_a_lease_that_expired_mid_turn_b_takes_over_and_continues_when_the_tool_returns_a_writes_nothing(copies: Any) -> None:
    cp = copies(script=[[call("c1", "t_slow"), END_CALLS], [text("B answers"), END_STOP]])
    a, b = cp.make("A"), cp.make("B")
    conv = await a.conversation()
    await a.runner.send(conv["id"], a.caller, message("go"))
    await a.log.slow_started.wait()
    cp.c.advance(LEASE_MS + 1000)
    await b.lease.take_over()
    assert (await cp.store.conversations.get(conv["id"]))["status"] == "interrupted"
    await b.runner.continue_(conv["id"], b.caller)
    await b.runner.idle(conv["id"])

    async def snapshot() -> str:
        import json
        return json.dumps([await cp.store.conversations.get(conv["id"]), await cp.store.events.after(conv["id"], 0, 1000), await cp.store.messages.all(conv["id"]), await cp.store.approvals.list(conv["id"])], sort_keys=True)

    before = await snapshot()
    assert (await cp.store.conversations.get(conv["id"]))["status"] == "idle"
    # A's tool returns now (its signal is set): everything A would write is refused
    await a.runner.stop(conv["id"])
    await a.runner.idle(conv["id"])
    assert await snapshot() == before


# ---- fix round 1 ----------------------------------------------------------------------------------------------------------------------------------


async def test_a_decision_made_on_the_other_copy_between_the_owners_read_and_its_waiting_write_is_not_lost(copies: Any) -> None:
    bus = TestBus()
    cp = copies(bus=bus, script=[[call("c1", "t_change", {"v": "1"}), END_CALLS], [text("went on"), END_STOP]])
    a, b = cp.make("A"), cp.make("B")
    conv = await a.conversation()
    release, held = asyncio.Event(), asyncio.Event()
    pending = cp.store.approvals.pending
    first = [True]

    async def slow_pending(conversation_id: str) -> Any:
        rows = await pending(conversation_id)
        if first[0]:
            first[0] = False
            held.set()
            await release.wait()
        return rows

    cp.store.approvals.pending = slow_pending
    await a.runner.send(conv["id"], a.caller, message("go"))
    await held.wait()
    ap = (await cp.store.approvals.list(conv["id"]))[0]
    await b.runner.decide(conv["id"], ap["id"], b.caller, {"decision": "approve"})
    release.set()
    await a.runner.idle(conv["id"])
    await b.runner.idle(conv["id"])
    for _ in range(100):
        if (await cp.store.conversations.get(conv["id"]))["status"] == "idle":
            break
        await asyncio.sleep(0.01)
    assert (await cp.store.conversations.get(conv["id"]))["status"] == "idle"
    assert len([x for x in a.log.calls + b.log.calls if x["tool"] == "t_change"]) == 1
    assert (await a.done_of(conv["id"]))["status"] == "completed"
    assert "ai:decided" in [t for t, _ in bus.published]


async def test_a_shutdown_that_races_a_scan_leaves_the_turn_restarting_and_no_run_starts(copies: Any) -> None:
    cp = copies(script=[[call("c1", "t_slow"), END_CALLS], [text("never"), END_STOP]])
    a = cp.make("A")
    conv = await a.conversation()
    await a.runner.send(conv["id"], a.caller, message("go"))
    await a.log.slow_started.wait()
    # A scan is in flight (its candidate list waits), the shutdown begins, the scan then sees the conversation A just suspended
    release = asyncio.Event()
    original = cp.store.conversations.take_over_candidates

    async def gated(now: str) -> Any:
        await release.wait()
        return await original(now)

    cp.store.conversations.take_over_candidates = gated
    a.lease.start()
    shutting = asyncio.ensure_future(a.lease.shutdown())
    asyncio.get_running_loop().call_later(0.15, release.set)
    await shutting
    assert (await cp.store.conversations.get(conv["id"]))["status"] == "restarting"
    assert len(a.provider.requests) == 1
    assert "done" not in await a.types(conv["id"])


async def test_a_request_during_the_shutdown_grace_starts_no_run_503_shutting_down(copies: Any) -> None:
    cp = copies(script=[[call("c1", "t_slow"), END_CALLS]], shutdown_grace_ms=300)
    a = cp.make("A", shutdown_grace_ms=300)
    conv, other = await a.conversation(), await a.conversation()
    interrupted = await a.conversation(status="interrupted")
    await a.runner.send(conv["id"], a.caller, message("go"))
    await a.log.slow_started.wait()
    shutting = asyncio.ensure_future(a.lease.shutdown())
    await asyncio.sleep(0.02)
    for coro in (a.runner.send(other["id"], a.caller, message("hi")), a.runner.continue_(interrupted["id"], a.caller)):
        error = await failure(coro)
        assert (error.code, error.status) == ("shutting_down", 503)
    await shutting
    assert (await a.store.conversations.get(other["id"]))["status"] == "idle"
    assert (await a.store.conversations.get(conv["id"]))["status"] == "restarting"


async def test_a_decision_during_the_shutdown_grace_is_refused_the_approval_stays_pending(copies: Any) -> None:
    cp = copies(script=[[call("c1", "t_slow"), call("c2", "t_change", {"v": "1"}), END_CALLS]], shutdown_grace_ms=300)
    a = cp.make("A", shutdown_grace_ms=300)
    first = await a.conversation()
    await a.runner.send(first["id"], a.caller, message("go"))
    await a.log.slow_started.wait()
    w2 = await a.conversation(status="waiting_approval")
    await a.store.approvals.create(approval("ap-w2", w2["id"], "x1"))
    shutting = asyncio.ensure_future(a.lease.shutdown())
    await asyncio.sleep(0.02)
    error = await failure(a.runner.decide(w2["id"], "ap-w2", a.caller, {"decision": "approve"}))
    assert (error.code, error.status) == ("shutting_down", 503)
    assert (await a.store.approvals.get("ap-w2"))["status"] == "pending"
    assert (await a.store.conversations.get(w2["id"]))["status"] == "waiting_approval"
    await shutting


async def test_a_send_on_a_restarting_conversation_is_turn_running_409_and_changes_nothing(copies: Any) -> None:
    cp = copies(script=[[text("no")]])
    a = cp.make("A")
    conv = await crashed(cp.store, {"status": "restarting", "leaseUntil": cp.c.iso(-1)})
    error = await failure(a.runner.send(conv["id"], a.caller, message("hi")))
    assert (error.code, error.status) == ("turn_running", 409)
    assert (await cp.store.conversations.get(conv["id"]))["status"] == "restarting"
    assert [m["role"] for m in await a.messages(conv["id"])] == ["user", "assistant"]


# ---- take-over after a crash ----------------------------------------------------------------------------------------------------------------------


async def test_a_running_conversation_whose_lease_expired_is_taken_over_as_interrupted_the_open_call_is_answered(copies: Any) -> None:
    cp = copies()
    b = cp.make("B")
    conv = await crashed(cp.store, {"ownerId": "dead", "leaseUntil": cp.c.iso(-1000)})
    await b.lease.take_over()
    got = await cp.store.conversations.get(conv["id"])
    assert got["status"] == "interrupted" and got.get("ownerId") is None
    assert await tool_results(b, conv["id"]) == [{"callId": "c1", "text": SENTENCES["interrupted"], "isError": True, "truncated": False}]
    done = await b.done_of(conv["id"])
    assert (done["status"], done["code"]) == ("error", "interrupted")


async def test_a_call_that_waits_for_the_person_keeps_waiting(copies: Any) -> None:
    cp = copies()
    b = cp.make("B")
    conv = await crashed(cp.store, {"ownerId": "dead", "leaseUntil": cp.c.iso(-1000)}, ["c1", "c2"])
    await cp.store.approvals.create(approval("ap1", conv["id"], "c2"))
    await b.lease.take_over()
    assert [r["callId"] for r in await tool_results(b, conv["id"])] == ["c1"]
    assert (await cp.store.approvals.get("ap1"))["status"] == "pending"


async def test_a_conversation_with_a_live_lease_held_by_the_other_copy_is_left_alone(copies: Any) -> None:
    cp = copies()
    b = cp.make("B")
    conv = await crashed(cp.store, {"ownerId": "A", "leaseUntil": cp.c.iso(30_000)})
    await b.lease.take_over()
    got = await cp.store.conversations.get(conv["id"])
    assert (got["status"], got["ownerId"]) == ("running", "A")
    assert await tool_results(b, conv["id"]) == []
    # The lease runs out: now it is B's
    cp.c.advance(31_000)
    await b.lease.take_over()
    assert (await cp.store.conversations.get(conv["id"]))["status"] == "interrupted"


async def test_only_one_of_two_copies_takes_a_conversation_over(copies: Any) -> None:
    cp = copies()
    b, d = cp.make("B"), cp.make("D")
    conv = await crashed(cp.store, {"ownerId": "dead", "leaseUntil": cp.c.iso(-1000)})
    await asyncio.gather(b.lease.take_over(), d.lease.take_over())
    assert len(await tool_results(b, conv["id"])) == 1
    assert len([e for e in await b.events(conv["id"]) if e["type"] == "done"]) == 1


async def test_waiting_approval_conversations_are_untouched_by_the_take_over_and_by_a_shutdown(copies: Any) -> None:
    cp = copies()
    a, b = cp.make("A"), cp.make("B")
    conv = await crashed(cp.store, {"status": "waiting_approval", "leaseUntil": cp.c.iso(-1000)})
    await cp.store.approvals.create(approval("ap1", conv["id"], "c1", args={}))
    await a.lease.shutdown()
    await b.lease.take_over()
    assert (await cp.store.conversations.get(conv["id"]))["status"] == "waiting_approval"
    assert await tool_results(b, conv["id"]) == []
    assert (await cp.store.approvals.get("ap1"))["status"] == "pending"


# ---- graceful shutdown ----------------------------------------------------------------------------------------------------------------------------


async def test_a_shutdown_leaves_the_turn_restarting_the_other_copy_answers_the_open_call_and_finishes_the_turn(copies: Any) -> None:
    cp = copies(script=[[call("c1", "t_slow"), END_CALLS], [text("finished by B"), END_STOP]])
    a, b = cp.make("A"), cp.make("B")
    conv = await a.conversation()
    await a.runner.send(conv["id"], a.caller, message("go"))
    await a.log.slow_started.wait()
    await a.lease.shutdown()
    left = await cp.store.conversations.get(conv["id"])
    assert left["status"] == "restarting" and left.get("ownerId") is None
    # The tool call did not finish within the grace: no result of it is stored
    assert await tool_results(a, conv["id"]) == []
    assert "done" not in await a.types(conv["id"])
    await b.lease.take_over()
    await b.runner.idle(conv["id"])
    first = (await tool_results(b, conv["id"]))[0]
    assert (first["callId"], first["isError"], first["text"]) == ("c1", True, SENTENCES["restarted"])
    assert (await cp.store.conversations.get(conv["id"]))["status"] == "idle"
    assert (await b.done_of(conv["id"]))["status"] == "completed"
    last = (await b.messages(conv["id"]))[-1]
    assert (last["role"], last["parts"]) == ("assistant", [{"kind": "text", "text": "finished by B"}])
    assert b.log.calls == []
    # The script's second step was consumed by B
    assert len(b.provider.requests) == 2


async def test_a_model_call_in_flight_is_stopped_at_once_and_made_again_by_the_next_copy(copies: Any) -> None:
    begun = asyncio.Event()
    calls = [0]

    async def chat(_request: Any, _connection: Any, signal: Any) -> Any:
        calls[0] += 1
        if calls[0] == 1:
            yield text("partial")
            begun.set()
            await signal.wait()
            return
        yield text("whole")
        yield {"type": "text", "delta": "ok"}
        yield END_STOP

    cp = copies(provider=custom_provider(chat))
    a, b = cp.make("A"), cp.make("B")
    conv = await a.conversation()
    await a.runner.send(conv["id"], a.caller, message("go"))
    await begun.wait()
    await a.lease.shutdown()
    assert (await a.store.conversations.get(conv["id"]))["status"] == "restarting"
    # Nothing of the cut call is kept: the history still ends with the person's message
    assert [m["role"] for m in await a.messages(conv["id"])] == ["user"]
    await b.lease.take_over()
    await b.runner.idle(conv["id"])
    assert [m["role"] for m in await b.messages(conv["id"])] == ["user", "assistant"]
    assert (await b.done_of(conv["id"]))["status"] == "completed"


async def test_a_restarting_conversation_whose_identity_no_longer_revalidates_becomes_interrupted(copies: Any) -> None:
    class Auth:
        protect_server = True

        async def revalidate(self, _context: Any) -> None:
            return None

    cp = copies()
    b = cp.make("B", identity=AiIdentity(auth=Auth(), anonymous=lambda: {"userId": "x", "userName": "x", "permissions": []}, now=cp.c.now))
    stored = {"context": {"userId": "u1", "userName": "Ann", "sessionId": "s1", "permissions": ["*"]}, "at": cp.c.iso()}
    conv = await crashed(cp.store, {"status": "restarting", "leaseUntil": cp.c.iso(-1)}, ["c1"], stored)
    await b.lease.take_over()
    assert (await cp.store.conversations.get(conv["id"]))["status"] == "interrupted"
    done = await b.done_of(conv["id"])
    assert (done["status"], done["code"]) == ("error", "identity_ended")
    assert (await tool_results(b, conv["id"]))[0]["text"] == SENTENCES["restarted"]
    assert len(b.provider.requests) == 0


# ---- stop on the copy that does not own the turn --------------------------------------------------------------------------------------------------


async def test_stop_on_the_copy_that_does_not_own_the_turn_reaches_the_copy_that_does_through_the_event_bus(copies: Any) -> None:
    bus = TestBus()
    cp = copies(bus=bus, script=[[call("c1", "t_slow"), END_CALLS]])
    a, b = cp.make("A"), cp.make("B")
    conv = await a.conversation()
    await a.runner.send(conv["id"], a.caller, message("go"))
    await a.log.slow_started.wait()
    await b.runner.stop(conv["id"])
    await a.runner.idle(conv["id"])
    assert bus.published == [("ai:stop", {"conversationId": conv["id"]})]
    assert (await a.done_of(conv["id"]))["status"] == "stopped"
    assert (await a.store.conversations.get(conv["id"]))["status"] == "idle"
    # The copy that does not run it started and stopped nothing itself
    assert b.log.calls == []
    assert len(await tool_results(a, conv["id"])) == 1


async def test_a_stop_for_a_conversation_this_copy_does_not_run_heard_on_the_bus_is_ignored(copies: Any) -> None:
    bus = TestBus()
    cp = copies(bus=bus)
    a = cp.make("A")
    conv = await a.conversation()
    await bus.publish("ai:stop", {"conversationId": conv["id"]})
    assert await a.events(conv["id"]) == []


# ---- the minute timer -----------------------------------------------------------------------------------------------------------------------------


async def aged(cp: Copies, retention_days: int) -> tuple[Harness, dict[str, Any], dict[str, Any], dict[str, Any], dict[str, Any]]:
    a = cp.make("A", lease={"ownerId": "A", "retentionDays": retention_days})
    old = cp.c.iso(-100 * 86_400_000)
    idle = await crashed(cp.store, {"status": "idle", "updatedAt": old}, [])
    interrupted = await crashed(cp.store, {"status": "interrupted", "updatedAt": old}, [])
    running = await crashed(cp.store, {"status": "running", "updatedAt": old, "ownerId": "A", "leaseUntil": cp.c.iso(30_000)}, [])
    fresh = await crashed(cp.store, {"status": "idle", "updatedAt": cp.c.iso(-86_400_000)}, [])
    return a, idle, interrupted, running, fresh


async def test_the_minute_timer_deletes_the_conversations_not_updated_for_retention_days_never_a_running_one(copies: Any) -> None:
    cp = copies()
    a, idle, interrupted, running, fresh = await aged(cp, 90)
    await a.lease.maintain()
    assert await cp.store.conversations.get(idle["id"]) is None
    assert await cp.store.conversations.get(interrupted["id"]) is None
    assert await cp.store.conversations.get(running["id"]) is not None
    assert await cp.store.conversations.get(fresh["id"]) is not None


async def test_the_minute_timer_deletes_none_when_retention_days_is_0(copies: Any) -> None:
    cp = copies()
    a, *all_ = await aged(cp, 0)
    await a.lease.maintain()
    for c in all_:
        assert await cp.store.conversations.get(c["id"]) is not None


async def test_the_minute_timer_deletes_the_events_of_finished_turns_older_than_a_day_and_keeps_those_of_a_running_turn(copies: Any) -> None:
    cp = copies()
    a = cp.make("A")
    done = await crashed(cp.store, {"status": "idle"}, [])
    live = await crashed(cp.store, {"status": "running", "ownerId": "A", "leaseUntil": cp.c.iso(LEASE_MS)}, [])
    for cid in (done["id"], live["id"]):
        await cp.store.events.append(cid, "turn", {})
    await a.lease.maintain()
    assert len(await cp.store.events.after(done["id"], 0, 10)) == 1
    cp.c.advance(EVENTS_KEPT_MS + 1000)
    await cp.store.conversations.update(live["id"], {"leaseUntil": cp.c.iso(LEASE_MS)})
    await a.lease.maintain()
    assert len(await cp.store.events.after(done["id"], 0, 10)) == 0
    assert len(await cp.store.events.after(live["id"], 0, 10)) == 1


async def test_the_timer_scans_at_start_and_stops_when_disposed(copies: Any) -> None:
    cp = copies()
    a = cp.make("A")
    scans = [0]
    original = cp.store.conversations.take_over_candidates

    async def counted(now: str) -> Any:
        scans[0] += 1
        return await original(now)

    cp.store.conversations.take_over_candidates = counted
    a.lease.start()
    for _ in range(100):
        if scans[0]:
            break
        await asyncio.sleep(0.01)
    assert scans[0] == 1
    a.lease.dispose()
    # no task is left behind by the timer
    await asyncio.sleep(0.05)
    assert scans[0] == 1


async def test_a_take_over_between_the_ownership_read_and_the_final_write_is_not_written_over(copies: Any) -> None:
    """The write that ends a turn is conditional on this copy still owning the conversation (the read before it is not enough)."""
    cp = copies(script=[[text("fine"), END_STOP]])
    a = cp.make("A")
    conv = await a.conversation()
    original = cp.store.conversations.update

    async def raced(conversation_id: str, patch: dict[str, Any], expect: Any = None) -> Any:
        if patch.get("status") == "idle" and patch.get("updatedAt"):
            # Another copy takes the conversation over right before this copy's write
            await original(conversation_id, {"ownerId": "B", "status": "interrupted"})
        return await original(conversation_id, patch, expect)

    cp.store.conversations.update = raced
    await a.runner.send(conv["id"], a.caller, message("go"))
    await a.runner.idle(conv["id"])
    got = await cp.store.conversations.get(conv["id"])
    assert (got["ownerId"], got["status"]) == ("B", "interrupted")
    assert "done" not in await a.types(conv["id"])
