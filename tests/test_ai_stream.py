"""The event stream of a conversation (spec 4.6): server-sent events with the sequence as id, reconnection with ``after``, comments, the turn without a client,
the end of a stream with its client and with the plugin.  Ported from Node ``ai-stream.test.ts``."""

from __future__ import annotations

import asyncio
import threading
import time
from typing import Any

import httpx
import pytest

from .ai_api_helpers import api_world
from .ai_helpers import END_CALLS, END_STOP, call, text

FAST = {"pollMs": 20, "commentMs": 5000}


def events_until_done(stream: Any) -> list[dict[str, Any]]:
    seen = []
    while True:
        e = stream.event()
        if e is None:
            return seen
        seen.append(e)
        if e["event"] == "done":
            return seen


def test_writes_each_event_with_event_the_type_id_the_seq_and_data_json() -> None:
    with api_world(script=[[text("Hel"), text("lo"), END_STOP]], sse=FAST) as s:
        id_ = s.conversation("ann")
        s.say("ann", id_, "hi")
        stream = s.stream("ann", id_, after=0)
        assert stream.status == 200 and "text/event-stream" in stream.content_type
        seen = events_until_done(stream)
        stream.close()
        assert [e["event"] for e in seen] == ["turn", "text", "text", "done"]
        stored = s.run(s.store.events.after(id_, 0, 100))
        assert [int(e["id"]) for e in seen] == [e["seq"] for e in stored]
        assert seen[1]["data"]["delta"] == "Hel" and seen[3]["data"] == {"status": "completed"}


def test_review_focus_4_a_client_that_reads_three_events_leaves_and_comes_back_with_after_3_gets_exactly_the_later_ones_once() -> None:
    with api_world(script=[[text("a"), text("b"), text("c"), text("d"), END_STOP]], sse=FAST) as s:
        id_ = s.conversation("ann")
        s.say("ann", id_, "hi")
        first = s.stream("ann", id_)
        got = [int(first.event()["id"]) for _ in range(3)]
        first.close()
        assert got == [1, 2, 3]
        second = s.stream("ann", id_, after=3)
        later = events_until_done(second)
        second.close()
        every = s.run(s.store.events.after(id_, 0, 100))
        assert [int(e["id"]) for e in later] == [e["seq"] for e in every if e["seq"] > 3]
        assert len({e["id"] for e in later}) == len(later)
        # Last-Event-ID does the same for a browser's own reconnect
        third = s.stream("ann", id_, headers={"Last-Event-ID": "3"})
        assert int(third.event()["id"]) == 4
        third.close()


def test_after_beyond_the_last_seq_waits_then_gets_the_next_event_once_it_is_written() -> None:
    with api_world(sse=FAST) as s:
        id_ = s.conversation("ann")
        stream = s.stream("ann", id_, after=2)
        s.run(s.store.events.append(id_, "turn", {"turnId": "t"}))
        s.run(s.store.events.append(id_, "text", {"messageId": "m", "delta": "a"}))
        time.sleep(0.1)
        s.run(s.store.events.append(id_, "text", {"messageId": "m", "delta": "b"}))
        nxt = stream.event()
        stream.close()
        assert int(nxt["id"]) == 3 and nxt["data"]["delta"] == "b"


def test_sends_a_comment_line_when_nothing_happens() -> None:
    with api_world(sse={"commentMs": 30, "pollMs": 20}) as s:
        id_ = s.conversation("ann")
        stream = s.stream("ann", id_)
        item = stream.next()
        stream.close()
        assert item is not None and "comment" in item and "event" not in item


def test_another_person_is_refused_404_an_auditor_may_read_and_a_bad_after_is_400() -> None:
    with api_world(sse=FAST) as s:
        id_ = s.conversation("ann")
        base = f"/conversations/{id_}/events"
        assert s.get("dan", base).status_code == 404
        assert s.get("ann", f"{base}?after=-1").status_code == 400
        assert s.get("ann", f"{base}?after=x").status_code == 400
        audit = s.stream("bob", id_)
        assert audit.status == 200
        audit.close()


def test_the_turn_completes_with_no_client_connected() -> None:
    with api_world(script=[[text("quiet"), END_STOP]], sse=FAST) as s:
        id_ = s.conversation("ann")
        assert s.send("post", "ann", f"/conversations/{id_}/messages", {"text": "hi"}).status_code == 202
        s.settled(id_)
        assert s.run(s.store.conversations.get(id_))["status"] == "idle"
        assert [e["type"] for e in s.run(s.store.events.after(id_, 0, 100))] == ["turn", "text", "done"]
        stream = s.stream("ann", id_)
        seen = [e["event"] for e in events_until_done(stream)]
        stream.close()
        assert seen == ["turn", "text", "done"]


def test_a_message_during_a_turn_is_409_turn_running_the_second_decision_on_one_approval_is_409_approval_stale() -> None:
    script = [[call("c1", "t_slow"), END_CALLS], [call("c2", "t_change", {"v": "1"}), END_CALLS], [text("ok"), END_STOP]]
    with api_world(script=script) as s:
        id_ = s.conversation("ann")
        assert s.send("post", "ann", f"/conversations/{id_}/messages", {"text": "go"}).status_code == 202
        s.wait_slow()
        busy = s.send("post", "ann", f"/conversations/{id_}/messages", {"text": "again"})
        assert busy.status_code == 409 and busy.json()["error"] == "turn_running"
        assert s.send("post", "ann", f"/conversations/{id_}/stop").status_code == 202
        s.settled(id_)
        s.say("ann", id_, "change")
        approval = s.get("ann", f"/conversations/{id_}").json()["approvals"][0]
        assert s.send("post", "ann", f"/conversations/{id_}/approvals/{approval['id']}", {"decision": "approve"}).status_code == 202
        again = s.send("post", "ann", f"/conversations/{id_}/approvals/{approval['id']}", {"decision": "approve"})
        assert again.status_code == 409 and again.json()["error"] == "approval_stale"
        s.settled(id_)


def test_lists_the_events_the_api_contract_names_including_restarting_approval_decided_expired_and_done_interrupted() -> None:
    with api_world(sse=FAST) as s:
        id_ = s.conversation("ann")
        s.run(s.store.events.append(id_, "restarting", {}))
        s.run(s.store.events.append(id_, "approval-decided", {"approvalId": "a", "status": "expired"}))
        s.run(s.store.events.append(id_, "done", {"status": "error", "code": "interrupted"}))
        stream = s.stream("ann", id_)
        seen = [stream.event() for _ in range(3)]
        stream.close()
        assert [e["event"] for e in seen] == ["restarting", "approval-decided", "done"]
        assert seen[1]["data"] == {"approvalId": "a", "status": "expired"} and seen[2]["data"]["code"] == "interrupted"


def test_a_stream_ends_with_its_client_and_leaves_no_task_behind() -> None:
    with api_world(sse=FAST) as s:
        id_ = s.conversation("ann")
        streams = s.plugin.streams
        stream = s.stream("ann", id_)
        time.sleep(0.2)
        assert streams.open_count == 1
        stream.close()
        for _ in range(100):
            if streams.open_count == 0:
                break
            time.sleep(0.05)
        assert streams.open_count == 0
        leftover = s.run(_pending_stream_tasks())
        assert leftover == 0


async def _pending_stream_tasks() -> int:
    import asyncio

    return len([t for t in asyncio.all_tasks() if "serve" in repr(t.get_coro()) and "AiStreams" in repr(t.get_coro())])


@pytest.mark.parametrize("how", ["plain", "restart"])
def test_a_shutdown_writes_restarting_to_an_open_stream_and_ends_it_without_waiting_for_the_client(how: str) -> None:
    """The real shutdown path (uvicorn asked to exit by a signal, or a restart asked): the open stream gets ``restarting`` and ends, so the server stops."""
    script = [[call("c1", "t_slow"), END_CALLS], [text("never"), END_STOP]]
    # the turn's running tool gets the shutdown grace (10 s) before the conversation is left ``restarting``: comments keep the read alive meanwhile
    with api_world(script=script, sse={"pollMs": 20, "commentMs": 500}) as s:
        id_ = s.conversation("ann")
        assert s.send("post", "ann", f"/conversations/{id_}/messages", {"text": "go"}).status_code == 202
        s.wait_slow()
        stream = s.stream("ann", id_)
        seen = []
        while not any(e["event"] == "tool-call" for e in seen):
            seen.append(stream.event())
        stopper = threading.Thread(target=lambda: s.stop(how))
        stopper.start()
        tail = []
        while True:
            e = stream.event()
            if e is None:
                break
            tail.append(e)
        stream.close()
        stopper.join(30)
        assert [e["event"] for e in tail].count("restarting") == 1
        assert [e for e in tail if e["event"] == "restarting"][0]["data"] == {}
        assert not s.thread.is_alive()


def test_a_flow_or_job_cannot_be_triggered_by_the_conversation_update_event_and_it_is_published_to_the_owner_alone() -> None:
    from qodalis_server_abstractions.events.policy import QdNormalizedDeclaration, normalize_event_audience, trigger_requirement

    with api_world(sse=FAST) as s:
        declaration = next(e for e in s.plugin.events if e.type == "ai:conversation-updated")
        audience, _ = normalize_event_audience(declaration)
        required = trigger_requirement(QdNormalizedDeclaration(type=declaration.type, description=declaration.description, group=declaration.group, audience=audience))
        assert required["ok"] is False and "single user" in required["reason"]
        seen: list[Any] = []
        s.run(_subscribe(s, seen))
        id_ = s.conversation("ann")
        for _ in range(100):
            if seen:
                break
            time.sleep(0.05)
        owner = s.run(s.store.conversations.get(id_))["userId"]
        assert seen and seen[0].data == {"conversationId": id_} and seen[0].audience.user_id == owner


async def _subscribe(s: Any, seen: list[Any]) -> None:
    s.cli.event_bus.subscribe("ai:conversation-updated", seen.append)


def test_the_shutdown_grace_of_running_tools_is_shorter_than_the_drain_timeout_of_a_restart() -> None:
    """Uvicorn ends open connections after the restart's drain timeout (10 s): the streams must get ``restarting`` before that, so the tool grace is shorter."""
    with api_world(sse=FAST) as s:
        drain = s.cli.builder.restart._options.drain_timeout
        assert s.plugin.runner.deps.shutdown_grace_ms == int((drain - 2) * 1000)
    with api_world(sse=FAST, config={"shutdownGraceMs": 1500}) as s:
        assert s.plugin.runner.deps.shutdown_grace_ms == 1500
