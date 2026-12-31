"""The conversation turn of the AI assistant: the scripted turns of the shared vectors file, then what only code can check (approvals, stop, limits,
provider failures, huge results, secrets).  Ported from Node ``ai-turn.test.ts`` (Review Focus 1, 2 and 3).  Every test waits on the runner (``idle``), never
on a clock, except the idle timeout test."""

from __future__ import annotations

import asyncio
import json
import os
import time
from typing import Any

import pytest

from qodalis_server_ai.approvals import args_hash
from qodalis_server_ai.results import redact_deep
from qodalis_server_ai.model import AiProviderError
from qodalis_server_ai.turn import AiError

from .ai_helpers import SECRET_VALUE, FakeToolProvider, Harness, _text, custom_provider, step_from_vector

with open(os.path.join(os.path.dirname(__file__), "fixtures", "2026-12-30-ai-assistant-vectors.json"), encoding="utf-8") as f:
    VECTORS = json.load(f)

END_STOP = {"type": "end", "reason": "stop"}
END_CALLS = {"type": "end", "reason": "tool-calls"}


def call(call_id: str, name: str, args: Any = None) -> dict[str, Any]:
    return {"type": "tool-call", "callId": call_id, "name": name, "args": {} if args is None else args}


def message(text: str) -> dict[str, Any]:
    return {"text": text}


@pytest.fixture
async def make():
    made: list[Harness] = []

    def build(**options: Any) -> Harness:
        h = Harness(**options)
        made.append(h)
        return h

    yield build
    for h in made:
        await h.dispose()


async def failure(coro: Any) -> AiError:
    with pytest.raises(AiError) as caught:
        await coro
    return caught.value


def code_and_status(error: AiError) -> tuple[str, int]:
    return error.code, error.status


def matches(actual: Any, expected: Any, path: str = "") -> str | None:
    """``expected`` is a partial match of ``actual``; a key ending in ``Contains`` is a substring test of the key without it."""
    if isinstance(expected, dict):
        if not isinstance(actual, dict):
            return f"{path}: expected an object, got {json.dumps(actual)}"
        for key, want in expected.items():
            if key.endswith("Contains"):
                got = actual.get(key[: -len("Contains")])
                if not isinstance(got, str) or want not in got:
                    return f"{path}.{key[:-8]}: {json.dumps(got)} does not contain {json.dumps(want)}"
                continue
            problem = matches(actual.get(key), want, f"{path}.{key}")
            if problem:
                return problem
        return None
    if isinstance(expected, list):
        if not isinstance(actual, list) or len(actual) != len(expected):
            return f"{path}: expected {len(expected)} items, got {json.dumps(actual)}"
        for i, want in enumerate(expected):
            problem = matches(actual[i], want, f"{path}[{i}]")
            if problem:
                return problem
        return None
    return None if json.dumps(actual) == json.dumps(expected) else f"{path}: expected {json.dumps(expected)}, got {json.dumps(actual)}"


@pytest.mark.parametrize("case", VECTORS["turns"]["cases"], ids=lambda c: c["name"])
async def test_scripted_turns(case: dict[str, Any], make: Any) -> None:
    h = make(script=[step_from_vector(s) for s in case["script"]], settings=case.get("settings"), **({"extra_tools": case["extraTools"]} if case.get("extraTools") else {}))
    conv = await h.conversation()
    for action in case["actions"]:
        if "send" in action:
            await h.runner.send(conv["id"], h.caller, message(action["send"]))
        else:
            call_id = action.get("approve") or action.get("deny")
            approval = await h.approval_of(conv["id"], call_id)
            assert approval is not None, f"an approval for {call_id}"
            decision = {"decision": "approve" if "approve" in action else "deny", **({"scope": action["scope"]} if action.get("scope") else {}),
                        **({"args": action["args"]} if action.get("args") else {}), **({"reason": action["reason"]} if action.get("reason") else {})}
            if action.get("expectError"):
                error = await failure(h.runner.decide(conv["id"], approval["id"], h.caller, decision))
                assert [error.code, error.status] == [action["expectError"]["code"], action["expectError"]["status"]]
            else:
                await h.runner.decide(conv["id"], approval["id"], h.caller, decision)
        await h.runner.idle(conv["id"])
    events = await h.events(conv["id"])
    assert [e["type"] for e in events] == [e["type"] for e in case["events"]]
    for i, want in enumerate(case["events"]):
        if want.get("data"):
            assert matches(events[i]["data"], want["data"], f"event {i} ({want['type']})") is None
    messages = await h.messages(conv["id"])
    assert [m["role"] for m in messages] == [m["role"] for m in case["messages"]]
    for i, want in enumerate(case["messages"]):
        assert matches(messages[i], want, f"message {i}") is None
    assert len(h.provider.requests) == case["providerCalls"]
    for r in case.get("requests") or []:
        request = h.provider.requests[r["call"] - 1]
        assert matches(request["messages"][-1], r["lastMessage"], "last message") is None
    last = events[-1]
    assert last["type"] == "done"
    assert (await h.store.conversations.get(conv["id"]))["status"] == ("waiting_approval" if last["data"]["status"] == "waiting_approval" else "idle")
    for e in events:
        assert json.loads(json.dumps(e)) == e


# ---- approvals in detail --------------------------------------------------------------------------------------------------------------------------


async def test_a_change_asks_first_the_tool_has_not_run_and_the_approval_holds_the_arguments_and_their_hash(make: Any) -> None:
    h = make(script=[[call("c1", "t_change", {"v": "1"}), END_CALLS], [{"type": "text", "delta": "ok"}, END_STOP]])
    conv = await h.conversation()
    await h.runner.send(conv["id"], h.caller, message("go"))
    await h.runner.idle(conv["id"])
    assert h.log.named("t_change") == []
    approval = await h.approval_of(conv["id"], "c1")
    assert matches(approval, {"tool": "t_change", "class": "change", "status": "pending", "args": {"v": "1"}, "argsHash": args_hash({"v": "1"})}) is None
    assert (await h.store.conversations.get(conv["id"]))["status"] == "waiting_approval"
    # the model is not called again until the decision
    assert len(h.provider.requests) == 1


async def test_approve_with_edited_arguments_binds_the_approval_to_them_and_the_tool_gets_them(make: Any) -> None:
    h = make(script=[[call("c1", "t_change", {"v": "1"}), END_CALLS], [{"type": "text", "delta": "ok"}, END_STOP]])
    conv = await h.conversation()
    await h.runner.send(conv["id"], h.caller, message("go"))
    await h.runner.idle(conv["id"])
    approval = await h.approval_of(conv["id"], "c1")
    await h.runner.decide(conv["id"], approval["id"], h.caller, {"decision": "approve", "args": {"v": "2"}})
    await h.runner.idle(conv["id"])
    assert [c["args"] for c in h.log.named("t_change")] == [{"v": "2"}]
    stored = await h.store.approvals.get(approval["id"])
    assert matches(stored, {"status": "approved", "scope": "once", "args": {"v": "2"}, "argsHash": args_hash({"v": "2"}), "decidedBy": "u1"}) is None
    note = next(m for m in await h.messages(conv["id"]) if m["role"] == "tool")["result"]["text"]
    assert note == '[The person changed the arguments before approving. The call ran with: {"v":"2"}]\nchanged:2'


async def test_edited_arguments_never_carry_the_mask_back_a_value_that_is_the_redacted_form_of_the_original_goes_back_to_the_original(make: Any) -> None:
    h = make(script=[[call("c1", "t_change", {"v": SECRET_VALUE, "note": "first", "nested": {"key": SECRET_VALUE, "keep": "a"}}), END_CALLS], [{"type": "text", "delta": "ok"}, END_STOP]])
    conv = await h.conversation()
    await h.runner.send(conv["id"], h.caller, message("go"))
    await h.runner.idle(conv["id"])
    approval = await h.approval_of(conv["id"], "c1")
    # What the approval view showed: the secret masked.  The person edits only ``note`` and ``nested.keep``
    shown = redact_deep(approval["args"])
    assert SECRET_VALUE not in json.dumps(shown)
    await h.runner.decide(conv["id"], approval["id"], h.caller, {"decision": "approve", "args": {**shown, "note": "second", "nested": {**shown["nested"], "keep": "b"}}})
    await h.runner.idle(conv["id"])
    expected = {"v": SECRET_VALUE, "note": "second", "nested": {"key": SECRET_VALUE, "keep": "b"}}
    assert [c["args"] for c in h.log.named("t_change")] == [expected]
    assert (await h.store.approvals.get(approval["id"]))["argsHash"] == args_hash(expected)


async def test_edited_arguments_where_the_person_typed_a_new_value_over_the_mask_keep_the_typed_value(make: Any) -> None:
    h = make(script=[[call("c1", "t_change", {"v": SECRET_VALUE}), END_CALLS], [{"type": "text", "delta": "ok"}, END_STOP]])
    conv = await h.conversation()
    await h.runner.send(conv["id"], h.caller, message("go"))
    await h.runner.idle(conv["id"])
    approval = await h.approval_of(conv["id"], "c1")
    await h.runner.decide(conv["id"], approval["id"], h.caller, {"decision": "approve", "args": {"v": "typed"}})
    await h.runner.idle(conv["id"])
    assert [c["args"] for c in h.log.named("t_change")] == [{"v": "typed"}]


async def test_approve_with_edited_arguments_that_fail_the_schema_is_a_400_and_the_approval_stays_pending(make: Any) -> None:
    h = make(script=[[call("c1", "t_change", {"v": "1"}), END_CALLS]])
    conv = await h.conversation()
    await h.runner.send(conv["id"], h.caller, message("go"))
    await h.runner.idle(conv["id"])
    approval = await h.approval_of(conv["id"], "c1")
    error = await failure(h.runner.decide(conv["id"], approval["id"], h.caller, {"decision": "approve", "args": {"v": 5}}))
    assert code_and_status(error) == ("bad_request", 400)
    assert (await h.store.approvals.get(approval["id"]))["status"] == "pending"


async def test_edited_arguments_that_target_the_assistants_own_settings_are_refused(make: Any) -> None:
    h = make(script=[[call("c1", "plugins_settings_set", {"plugin": "flows", "changes": {}}), END_CALLS]])
    conv = await h.conversation()
    await h.runner.send(conv["id"], h.caller, message("go"))
    await h.runner.idle(conv["id"])
    approval = await h.approval_of(conv["id"], "c1")
    error = await failure(h.runner.decide(conv["id"], approval["id"], h.caller, {"decision": "approve", "args": {"plugin": "ai-ollama", "changes": {}}}))
    assert code_and_status(error) == ("bad_request", 400)
    assert h.log.named("plugins_settings_set") == []


async def test_a_conversation_grant_covers_change_never_destructive_or_the_shell(make: Any) -> None:
    h = make(settings={"shell": True}, script=[[call("c1", "t_change", {"v": "1"}), call("c2", "t_delete", {"id": "1"}), call("c3", "shell_run", {"command": "ls"}), END_CALLS], [END_STOP]])
    conv = await h.conversation()
    await h.runner.send(conv["id"], h.caller, message("go"))
    await h.runner.idle(conv["id"])
    a1, a2, a3 = [await h.approval_of(conv["id"], i) for i in ("c1", "c2", "c3")]
    assert code_and_status(await failure(h.runner.decide(conv["id"], a2["id"], h.caller, {"decision": "approve", "scope": "conversation"}))) == ("bad_request", 400)
    assert code_and_status(await failure(h.runner.decide(conv["id"], a3["id"], h.caller, {"decision": "approve", "scope": "conversation"}))) == ("bad_request", 400)
    await h.runner.decide(conv["id"], a1["id"], h.caller, {"decision": "approve", "scope": "conversation"})
    assert (await h.store.conversations.get(conv["id"]))["grants"] == ["t_change"]
    # the batch goes on only when every approval is decided: nothing ran yet
    assert [c["tool"] for c in h.log.calls] == []
    await h.runner.decide(conv["id"], a2["id"], h.caller, {"decision": "deny"})
    await h.runner.decide(conv["id"], a3["id"], h.caller, {"decision": "deny", "reason": "no shell"})
    await h.runner.idle(conv["id"])
    assert [c["tool"] for c in h.log.calls] == ["t_change"]
    # the results come in the order of the calls
    assert [m["result"]["callId"] for m in await h.messages(conv["id"]) if m["role"] == "tool"] == ["c1", "c2", "c3"]


async def test_the_shell_tools_ask_and_cannot_be_granted_even_for_a_read_looking_call(make: Any) -> None:
    h = make(settings={"shell": True}, script=[[call("c1", "shell_read"), call("c2", "shell_run", {"command": "ls"}), END_CALLS]])
    conv = await h.conversation()
    await h.runner.send(conv["id"], h.caller, message("go"))
    await h.runner.idle(conv["id"])
    assert [c["tool"] for c in h.log.calls] == ["shell_read"]
    assert (await h.approval_of(conv["id"], "c2"))["class"] == "destructive"
    asked = next(e for e in await h.events(conv["id"]) if e["type"] == "approval" and e["data"]["callId"] == "c2")
    assert asked["data"]["canGrant"] is False


async def test_approving_and_denying_are_audited_with_the_tool_and_the_hash_of_the_arguments(make: Any) -> None:
    audit: list[dict[str, Any]] = []
    h = make(audit=audit.append, script=[[call("c1", "t_change", {"v": "1"}), call("c2", "t_change", {"v": "2"}), END_CALLS], [END_STOP]])
    conv = await h.conversation()
    await h.runner.send(conv["id"], h.caller, message("go"))
    await h.runner.idle(conv["id"])
    await h.runner.decide(conv["id"], (await h.approval_of(conv["id"], "c1"))["id"], h.caller, {"decision": "approve", "args": {"v": "9"}})
    await h.runner.decide(conv["id"], (await h.approval_of(conv["id"], "c2"))["id"], h.caller, {"decision": "deny"})
    await h.runner.idle(conv["id"])
    assert [(e["action"], e["tool"], e["argsHash"], e["conversationId"], e["userId"]) for e in audit] == [
        ("ai.approval.approved", "t_change", args_hash({"v": "9"}), conv["id"], "u1"),
        ("ai.approval.denied", "t_change", args_hash({"v": "2"}), conv["id"], "u1"),
    ]


async def test_a_decision_of_someone_elses_conversation_or_on_an_approval_of_another_conversation_is_not_found(make: Any) -> None:
    h = make(script=[[call("c1", "t_change", {"v": "1"}), END_CALLS]])
    conv, other = await h.conversation(), await h.conversation()
    await h.runner.send(conv["id"], h.caller, message("go"))
    await h.runner.idle(conv["id"])
    approval = await h.approval_of(conv["id"], "c1")
    assert code_and_status(await failure(h.runner.decide(other["id"], approval["id"], h.caller, {"decision": "approve"}))) == ("not_found", 404)
    assert code_and_status(await failure(h.runner.decide(conv["id"], approval["id"], {**h.caller, "userId": "u2"}, {"decision": "approve"}))) == ("not_found", 404)
    assert (await h.store.approvals.get(approval["id"]))["status"] == "pending"


async def test_a_new_message_while_approvals_wait_closes_the_open_calls_and_starts_a_new_turn(make: Any) -> None:
    h = make(script=[[call("c1", "t_change", {"v": "1"}), END_CALLS], [{"type": "text", "delta": "fresh"}, END_STOP]])
    conv = await h.conversation()
    await h.runner.send(conv["id"], h.caller, message("go"))
    await h.runner.idle(conv["id"])
    await h.runner.send(conv["id"], h.caller, message("never mind"))
    await h.runner.idle(conv["id"])
    assert (await h.approval_of(conv["id"], "c1"))["status"] == "expired"
    messages = await h.messages(conv["id"])
    assert [m["role"] for m in messages] == ["user", "assistant", "tool", "user", "assistant"]
    assert matches(messages[2]["result"], {"callId": "c1", "isError": True}) is None
    assert h.log.named("t_change") == []
    assert (await h.store.conversations.get(conv["id"]))["status"] == "idle"


# ---- stop -----------------------------------------------------------------------------------------------------------------------------------------


async def test_stop_during_a_tool_its_signal_is_set_the_turn_ends_stopped_and_the_pending_approvals_expire(make: Any) -> None:
    h = make(script=[[call("c1", "t_change", {"v": "1"}), call("c2", "t_slow"), call("c3", "t_read"), END_CALLS]])
    conv = await h.conversation()
    await h.runner.send(conv["id"], h.caller, message("go"))
    await h.log.slow_started.wait()
    slow = h.log.named("t_slow")[0]
    assert not slow["signal"].is_set()
    await h.runner.stop(conv["id"])
    assert slow["signal"].is_set()
    assert matches(await h.done_of(conv["id"]), {"status": "stopped"}) is None
    assert (await h.store.conversations.get(conv["id"]))["status"] == "idle"
    assert (await h.approval_of(conv["id"], "c1"))["status"] == "expired"
    # t_read after the slow one never ran, and every call has a result so the next request is valid
    assert [c["tool"] for c in h.log.calls] == ["t_slow"]
    assert sorted(m["result"]["callId"] for m in await h.messages(conv["id"]) if m["role"] == "tool") == ["c1", "c2", "c3"]
    assert "done" in await h.types(conv["id"])


async def test_stop_during_the_model_call_what_was_produced_is_stored_and_the_turn_ends_stopped(make: Any) -> None:
    started = asyncio.Event()

    async def chat(_request: Any, _connection: Any, signal: Any) -> Any:
        yield {"type": "text", "delta": "partial"}
        started.set()
        await signal.wait()

    h = make(provider=custom_provider(chat))
    conv = await h.conversation()
    await h.runner.send(conv["id"], h.caller, message("go"))
    await started.wait()
    await h.runner.stop(conv["id"])
    assert matches(await h.done_of(conv["id"]), {"status": "stopped"}) is None
    assert [(m["role"], m["parts"]) for m in await h.messages(conv["id"])] == [("user", [{"kind": "text", "text": "go"}]), ("assistant", [{"kind": "text", "text": "partial"}])]
    assert (await h.store.conversations.get(conv["id"]))["status"] == "idle"


async def test_stop_on_a_conversation_that_waits_for_approvals_expires_them_and_closes_the_open_calls(make: Any) -> None:
    h = make(script=[[call("c1", "t_change", {"v": "1"}), END_CALLS]])
    conv = await h.conversation()
    await h.runner.send(conv["id"], h.caller, message("go"))
    await h.runner.idle(conv["id"])
    await h.runner.stop(conv["id"])
    assert (await h.approval_of(conv["id"], "c1"))["status"] == "expired"
    assert matches(await h.done_of(conv["id"]), {"status": "stopped"}) is None
    assert (await h.store.conversations.get(conv["id"]))["status"] == "idle"
    assert len([m for m in await h.messages(conv["id"]) if m["role"] == "tool"]) == 1
    # stopping an idle conversation does nothing
    count = len(await h.events(conv["id"]))
    await h.runner.stop(conv["id"])
    assert len(await h.events(conv["id"])) == count


# ---- limits ---------------------------------------------------------------------------------------------------------------------------------------

from datetime import datetime, timezone  # noqa: E402


async def test_the_daily_budget_of_the_person_refuses_a_new_turn_and_so_does_the_server_month(make: Any) -> None:
    now = datetime(2026, 12, 30, 12, tzinfo=timezone.utc)
    h = make(now=lambda: now, settings={"dailyTokensPerUser": 100, "monthlyTokens": 0}, script=[[END_STOP]])
    conv = await h.conversation()
    row = {"conversationId": conv["id"], "purpose": "assistant", "providerType": "test", "model": "test-model", "cacheRead": 0, "cacheWrite": 0, "output": 0}
    await h.store.usage.add({**row, "userId": "u1", "input": 100, "at": "2026-12-30T01:00:00.000Z"})
    assert code_and_status(await failure(h.runner.send(conv["id"], h.caller, message("go")))) == ("budget_user", 429)
    # yesterday's use does not count, nor does another person's
    h2 = make(now=lambda: now, settings={"dailyTokensPerUser": 100}, script=[[END_STOP]])
    c2 = await h2.conversation()
    await h2.store.usage.add({**row, "conversationId": c2["id"], "userId": "u1", "input": 500, "at": "2026-12-29T23:59:59.000Z"})
    await h2.store.usage.add({**row, "conversationId": c2["id"], "userId": "u2", "input": 500, "at": "2026-12-30T01:00:00.000Z"})
    assert await h2.runner.send(c2["id"], h2.caller, message("go")) is not None
    await h2.runner.idle(c2["id"])
    h3 = make(now=lambda: now, settings={"dailyTokensPerUser": 0, "monthlyTokens": 1000}, script=[[END_STOP]])
    c3 = await h3.conversation()
    await h3.store.usage.add({**row, "conversationId": c3["id"], "userId": "u9", "input": 1000, "at": "2026-12-02T01:00:00.000Z"})
    assert code_and_status(await failure(h3.runner.send(c3["id"], h3.caller, message("go")))) == ("budget_server", 429)
    # nothing was stored by the refused turns
    assert await h3.messages(c3["id"]) == []
    assert (await h3.store.conversations.get(c3["id"]))["status"] == "idle"


async def test_the_budget_is_checked_before_each_model_call(make: Any) -> None:
    h = make(settings={"dailyTokensPerUser": 100}, script=[[call("c1", "t_read"), {"type": "usage", "input": 100, "output": 20}, END_CALLS], [END_STOP]])
    conv = await h.conversation()
    await h.runner.send(conv["id"], h.caller, message("go"))
    await h.runner.idle(conv["id"])
    assert matches(await h.done_of(conv["id"]), {"status": "error", "code": "budget_user"}) is None
    assert len(h.provider.requests) == 1
    assert await h.store.usage.sum_billable("u1", "2026-01-01T00:00:00.000Z", "2999-01-01T00:00:00.000Z") == 120
    assert matches((await h.store.conversations.get(conv["id"]))["tokens"], {"input": 100, "output": 20}) is None


async def test_usage_rows_are_written_per_model_call(make: Any) -> None:
    h = make(script=[[call("c1", "t_read"), {"type": "usage", "input": 10, "output": 5, "cacheRead": 100, "cacheWrite": 2}, END_CALLS], [{"type": "usage", "input": 20, "output": 1}, END_STOP]])
    conv = await h.conversation()
    await h.runner.send(conv["id"], h.caller, message("go"))
    await h.runner.idle(conv["id"])
    total = await h.store.usage.by_day("u1", "2000-01-01T00:00:00.000Z", "2999-01-01T00:00:00.000Z")
    assert sum(d["input"] for d in total) == 30
    assert sum(d["billable"] for d in total) == 10 + 5 + 2 + 10 + 20 + 1


async def test_a_second_send_on_a_running_conversation_is_turn_running_and_a_third_concurrent_turn_is_too_many_turns(make: Any) -> None:
    gates: list[asyncio.Event] = []

    async def chat(_request: Any, _connection: Any, _signal: Any) -> Any:
        gate = asyncio.Event()
        gates.append(gate)
        await gate.wait()
        yield {"type": "text", "delta": "ok"}
        yield END_STOP

    async def wait_for(n: int) -> None:
        while len(gates) < n:
            await asyncio.sleep(0.005)

    h = make(provider=custom_provider(chat))
    a, b, c = await h.conversation(), await h.conversation(), await h.conversation()
    await h.runner.send(a["id"], h.caller, message("1"))
    assert code_and_status(await failure(h.runner.send(a["id"], h.caller, message("again")))) == ("turn_running", 409)
    await h.runner.send(b["id"], h.caller, message("2"))
    assert code_and_status(await failure(h.runner.send(c["id"], h.caller, message("3")))) == ("too_many_turns", 429)
    assert await h.messages(c["id"]) == []
    # another person is not limited by it
    other = await h.conversation(userId="u2")
    assert await h.runner.send(other["id"], {**h.caller, "userId": "u2"}, message("x")) is not None
    await wait_for(3)
    for g in gates:
        g.set()
    await asyncio.gather(h.runner.idle(a["id"]), h.runner.idle(b["id"]))
    # finished turns free the slot
    assert await h.runner.send(c["id"], h.caller, message("3")) is not None
    await wait_for(4)
    for g in gates:
        g.set()
    await h.runner.idle(c["id"])
    await h.runner.idle(other["id"])


async def test_a_conversation_of_someone_else_is_not_found_and_an_unconfigured_assistant_is_not_configured(make: Any) -> None:
    h = make(script=[[END_STOP]])
    conv = await h.conversation()
    assert code_and_status(await failure(h.runner.send(conv["id"], {**h.caller, "userId": "u2"}, message("x")))) == ("not_found", 404)
    assert code_and_status(await failure(h.runner.send("nope", h.caller, message("x")))) == ("not_found", 404)
    h.settings["model"] = ""
    assert code_and_status(await failure(h.runner.send(conv["id"], h.caller, message("x")))) == ("not_configured", 503)
    h.settings["model"] = "test-model"
    assert code_and_status(await failure(h.runner.send(conv["id"], h.caller, message("   ")))) == ("bad_request", 400)
    h.settings["models"] = [{"id": "test-model", "capabilities": {"tools": False}, "listed": "manual"}]
    h.providers.invalidate()
    assert code_and_status(await failure(h.runner.send(conv["id"], h.caller, message("x")))) == ("capability_missing", 400)


# ---- the provider fails (review focus 1) ----------------------------------------------------------------------------------------------------------


async def test_a_provider_that_throws_after_two_text_deltas_ends_in_error_stores_the_text_and_the_next_send_works(make: Any) -> None:
    n = [0]

    async def chat(_request: Any, _connection: Any, _signal: Any) -> Any:
        n[0] += 1
        if n[0] == 1:
            yield {"type": "text", "delta": "one "}
            yield {"type": "text", "delta": "two"}
            raise AiProviderError("overloaded", "https://secret.example/v1 said no")
        yield {"type": "text", "delta": "again"}
        yield {"type": "text", "delta": "ok"}
        yield END_STOP

    h = make(provider=custom_provider(chat))
    conv = await h.conversation()
    await h.runner.send(conv["id"], h.caller, message("first"))
    await h.runner.idle(conv["id"])
    assert matches(await h.done_of(conv["id"]), {"status": "error", "code": "provider_unavailable"}) is None
    # no retry once something was shown, and the provider's own message (it may name a URL) is not passed on
    assert n[0] == 1
    assert "secret.example" not in json.dumps(await h.events(conv["id"]))
    assert [(m["role"], m["parts"]) for m in await h.messages(conv["id"])] == [("user", [{"kind": "text", "text": "first"}]), ("assistant", [{"kind": "text", "text": "one two"}])]
    assert (await h.store.conversations.get(conv["id"]))["status"] == "idle"
    await h.runner.send(conv["id"], h.caller, message("second"))
    await h.runner.idle(conv["id"])
    assert matches(await h.done_of(conv["id"]), {"status": "completed"}) is None


async def test_a_provider_that_never_yields_with_an_idle_timeout_of_50_ms_ends_in_error_within_a_second(make: Any) -> None:
    async def chat(_request: Any, _connection: Any, _signal: Any) -> Any:
        await asyncio.Event().wait()
        yield {"type": "text", "delta": "ok"}
        yield END_STOP

    h = make(provider=custom_provider(chat), idle_timeout_ms=50)
    conv = await h.conversation()
    started = time.monotonic()
    await h.runner.send(conv["id"], h.caller, message("go"))
    await h.runner.idle(conv["id"])
    assert time.monotonic() - started < 1
    assert matches(await h.done_of(conv["id"]), {"status": "error", "code": "provider_unavailable", "message": "The model provider did not answer in time."}) is None
    assert (await h.store.conversations.get(conv["id"]))["status"] == "idle"
    # the person's message is kept, no assistant message for nothing
    assert [m["role"] for m in await h.messages(conv["id"])] == ["user"]


async def test_a_stream_that_ends_without_an_end_event_and_one_that_ends_with_error_are_final_errors(make: Any) -> None:
    h = make(script=[[{"type": "text", "delta": "half"}], [{"type": "end", "reason": "error", "message": "https://x.example broke"}]])
    conv = await h.conversation()
    await h.runner.send(conv["id"], h.caller, message("a"))
    await h.runner.idle(conv["id"])
    assert matches(await h.done_of(conv["id"]), {"status": "error", "code": "provider_unavailable"}) is None
    await h.runner.send(conv["id"], h.caller, message("b"))
    await h.runner.idle(conv["id"])
    assert matches(await h.done_of(conv["id"]), {"status": "error", "code": "provider_unavailable"}) is None
    assert "x.example" not in json.dumps(await h.events(conv["id"]))


async def test_a_refusal_is_stored_as_the_answer_and_the_turn_completes(make: Any) -> None:
    h = make(script=[[{"type": "end", "reason": "refused", "message": "I cannot help with that"}]])
    conv = await h.conversation()
    await h.runner.send(conv["id"], h.caller, message("a"))
    await h.runner.idle(conv["id"])
    assert matches(await h.done_of(conv["id"]), {"status": "completed"}) is None
    assert (await h.messages(conv["id"]))[1]["parts"] == [{"kind": "text", "text": "I cannot help with that"}]


async def test_rate_limits_wait_as_long_as_the_provider_says(make: Any) -> None:
    seen: list[tuple[int, Any]] = []

    def delay(attempt: int, error: AiProviderError) -> float:
        seen.append((attempt, error.retry_after_ms))
        return 0

    h = make(script=[AiProviderError("rate_limited", "slow down", 1234), [{"type": "text", "delta": "ok"}, END_STOP]], retry_delay_ms=delay)
    conv = await h.conversation()
    await h.runner.send(conv["id"], h.caller, message("a"))
    await h.runner.idle(conv["id"])
    assert seen == [(1, 1234)]
    assert matches(await h.done_of(conv["id"]), {"status": "completed"}) is None


async def test_dispose_stops_a_running_turn_and_leaves_nothing_running(make: Any) -> None:
    async def chat(_request: Any, _connection: Any, signal: Any) -> Any:
        await signal.wait()
        return
        yield  # pragma: no cover

    h = make(provider=custom_provider(chat))
    conv = await h.conversation()
    await h.runner.send(conv["id"], h.caller, message("go"))
    await h.runner.dispose()
    await h.runner.idle(conv["id"])
    assert (await h.store.conversations.get(conv["id"]))["status"] == "idle"
    assert matches(await h.done_of(conv["id"]), {"status": "stopped"}) is None


# ---- tool calls (review focus 2 and 3) ------------------------------------------------------------------------------------------------------------


async def test_a_huge_result_is_cut_for_the_model_stored_to_one_mib_and_four_thousand_characters_in_the_event(make: Any) -> None:
    h = make(script=[[call("c1", "t_big"), END_CALLS], [{"type": "text", "delta": "seen"}, END_STOP]])
    conv = await h.conversation()
    await h.runner.send(conv["id"], h.caller, message("go"))
    await h.runner.idle(conv["id"])
    tool_message = next(m for m in h.provider.requests[1]["messages"] if m["role"] == "tool")
    assert len(tool_message["text"]) <= 20000
    import re
    assert re.search(r"\n\[\.\.\. \d+ characters cut \.\.\.\]\n", tool_message["text"])
    stored = next(m for m in await h.messages(conv["id"]) if m["role"] == "tool")
    assert 20000 < len(stored["result"]["text"]) <= 1024 * 1024
    assert stored["result"]["truncated"] is True
    events = await h.events(conv["id"])
    result = next(e for e in events if e["type"] == "tool-result")["data"]
    assert len(result["text"]) <= 4000 and result["truncated"] is True
    for e in events:
        assert json.loads(json.dumps(e)) == e


async def test_a_short_result_is_not_marked_truncated(make: Any) -> None:
    h = make(script=[[call("c1", "t_read", {"q": "x"}), END_CALLS], [END_STOP]])
    conv = await h.conversation()
    await h.runner.send(conv["id"], h.caller, message("go"))
    await h.runner.idle(conv["id"])
    assert matches(next(m for m in await h.messages(conv["id"]) if m["role"] == "tool")["result"], {"truncated": False, "isError": False}) is None


async def test_a_secret_in_a_tool_result_never_reaches_the_provider_the_stored_message_or_the_events(make: Any) -> None:
    h = make(script=[[call("c1", "t_secret"), END_CALLS], [{"type": "text", "delta": "ok"}, END_STOP]])
    conv = await h.conversation()
    await h.runner.send(conv["id"], h.caller, message("go"))
    await h.runner.idle(conv["id"])
    requests = json.dumps(h.provider.requests, ensure_ascii=False)
    assert SECRET_VALUE not in requests
    assert SECRET_VALUE not in json.dumps(await h.messages(conv["id"]))
    assert SECRET_VALUE not in json.dumps(await h.events(conv["id"]))
    assert "the key is ••••" in requests
    assert next(m for m in await h.messages(conv["id"]) if m["role"] == "tool")["result"]["text"] == "the key is ••••"


async def test_tools_run_with_the_origin_of_the_assistant_and_the_conversation(make: Any) -> None:
    h = make(script=[[call("c1", "t_read"), END_CALLS], [END_STOP]])
    conv = await h.conversation()
    await h.runner.send(conv["id"], h.caller, message("go"))
    await h.runner.idle(conv["id"])
    assert h.log.calls[0]["origin"] == {"kind": "ai", "id": conv["id"]}


async def test_a_tool_that_reports_an_error_gives_the_model_an_error_result_and_the_turn_goes_on(make: Any) -> None:
    h = make(script=[[call("c1", "t_slow"), END_CALLS], [END_STOP]])
    conv = await h.conversation()
    await h.runner.send(conv["id"], h.caller, message("go"))
    await h.log.slow_started.wait()
    await h.runner.stop(conv["id"])
    assert matches(next(m for m in await h.messages(conv["id"]) if m["role"] == "tool")["result"], {"callId": "c1", "isError": True, "text": "aborted"}) is None


async def test_the_model_asks_for_something_malformed_each_becomes_an_error_result_and_nothing_runs(make: Any) -> None:
    h = make(script=[[call("c1", "no_such_tool"), call("c2", "t_change", {"v": 5}), call("c3", "t_read", "text"), call("c4", "t_read", {"q": "a"}), call("c4", "t_read", {"q": "b"}), END_CALLS], [{"type": "text", "delta": "ok"}, END_STOP]])
    conv = await h.conversation()
    await h.runner.send(conv["id"], h.caller, message("go"))
    await h.runner.idle(conv["id"])
    results = {m["result"]["callId"]: m["result"] for m in await h.messages(conv["id"]) if m["role"] == "tool"}
    assert results["c1"]["text"] == "Unknown tool" and results["c1"]["isError"]
    assert results["c2"]["text"].startswith("Invalid arguments for tool t_change:")
    assert results["c3"]["text"] == "Invalid arguments: the arguments of a call must be an object"
    assert results["c4"]["isError"] is False and results["c4~2"]["text"] == "Duplicate call id: the call was not run."
    assert [(c["tool"], c["args"]) for c in h.log.calls] == [("t_read", {"q": "a"})]
    assert matches(await h.done_of(conv["id"]), {"status": "completed"}) is None


async def test_the_stored_result_as_a_whole_is_at_most_one_mib_of_utf8_blocks_go_first_then_the_text_is_cut_by_bytes(make: Any) -> None:
    h = make(script=[[call("c1", "t_wide"), call("c2", "t_utf8"), END_CALLS], [END_STOP]])
    conv = await h.conversation()
    await h.runner.send(conv["id"], h.caller, message("go"))
    await h.runner.idle(conv["id"])
    for m in (m for m in await h.messages(conv["id"]) if m["role"] == "tool"):
        r = m["result"]
        total = len(r["text"].encode()) + len(json.dumps(r.get("blocks") or "")) + len(json.dumps(r.get("structured") or ""))
        assert total <= 1024 * 1024 + 4
        assert r["truncated"] is True
    wide = next(m for m in await h.messages(conv["id"]) if m["role"] == "tool" and m["result"]["callId"] == "c1")["result"]
    assert "blocks" not in wide


# ---- wave G: areas, preloaded tools, the guide topic, repeated failures, empty answers ----------------------------------------------------------------------

OK_TEXT = {"type": "text", "delta": "ok"}


async def run_turn(h: Harness, text: str) -> dict[str, Any]:
    conv = await h.conversation()
    await h.runner.send(conv["id"], h.caller, message(text))
    await h.runner.idle(conv["id"])
    return conv


async def test_with_more_than_40_tools_the_instructions_name_the_areas_with_fewer_they_do_not(make: Any) -> None:
    many = make(extra_tools=50, script=[[OK_TEXT, END_STOP]])
    await run_turn(many, "go")
    system = many.provider.requests[0]["system"]
    assert "Tools of this server by area (find and load them with tools_search): " in system
    assert system.index("The server is") < system.index("Tools of this server by area") < system.index("The person is")
    few = make(script=[[OK_TEXT, END_STOP]])
    await run_turn(few, "go")
    assert "Tools of this server by area" not in few.provider.requests[0]["system"]


async def test_the_tools_that_fit_the_message_are_loaded_before_the_first_step_with_no_event(make: Any) -> None:
    h = make(extra_tools=50, script=[[OK_TEXT, END_STOP]])
    conv = await run_turn(h, "Run the tool 30 for me")
    loaded = (await h.store.conversations.get(conv["id"]))["loadedTools"]
    assert loaded == ["f_30"]
    assert "f_30" in [t["name"] for t in h.provider.requests[0]["tools"]]
    assert await h.types(conv["id"]) == ["turn", "text", "done"]
    none = make(extra_tools=50, script=[[OK_TEXT, END_STOP]])
    c2 = await run_turn(none, "go")
    assert (await none.store.conversations.get(c2["id"]))["loadedTools"] == []
    few = make(script=[[OK_TEXT, END_STOP]])
    c3 = await run_turn(few, "Run the tool 30 for me")
    assert (await few.store.conversations.get(c3["id"]))["loadedTools"] == []


async def test_the_guide_topic_of_the_request_is_the_last_part_of_the_instructions_of_every_call(make: Any) -> None:
    h = make(script=[[call("c1", "t_read"), END_CALLS], [OK_TEXT, END_STOP]])
    await run_turn(h, "Create a flow that runs every day")
    for r in h.provider.requests:
        assert "Guide for this request (topic flows), follow it:" in r["system"]
    assert h.provider.requests[0]["system"].index("Guide for this request") > h.provider.requests[0]["system"].index("The person is")
    none = make(script=[[OK_TEXT, END_STOP]])
    await run_turn(none, "hello there")
    assert "Guide for this request" not in none.provider.requests[0]["system"]


async def test_a_call_that_failed_is_not_run_again_in_the_same_turn_but_may_run_in_the_next(make: Any) -> None:
    h = make(script=[[call("c1", "t_fail", {"q": "x", "nested": {"a": 1, "b": 2}}), END_CALLS],
                     [call("c2", "t_fail", {"nested": {"b": 2, "a": 1}, "q": "x"}), call("c3", "t_read", {"q": "a"}), call("c4", "t_read", {"q": "a"}), END_CALLS],
                     [OK_TEXT, END_STOP], [call("c5", "t_fail", {"q": "x", "nested": {"a": 1, "b": 2}}), END_CALLS], [OK_TEXT, END_STOP]])
    conv = await run_turn(h, "go")
    results = [m["result"] for m in await h.messages(conv["id"]) if m["role"] == "tool"]
    assert [(r["callId"], r["isError"]) for r in results] == [("c1", True), ("c2", True), ("c3", False), ("c4", False)]
    assert results[1]["text"] == "You already made this exact call in this turn and it failed with: failed:x. Change the arguments, use another tool, or tell the person what is missing."
    assert len([c for c in h.log.calls if c["tool"] == "t_fail"]) == 1
    assert len([c for c in h.log.calls if c["tool"] == "t_read"]) == 2
    await h.runner.send(conv["id"], h.caller, message("again"))
    await h.runner.idle(conv["id"])
    assert len([c for c in h.log.calls if c["tool"] == "t_fail"]) == 2


async def test_a_refusal_is_remembered_too_a_denial_by_the_person_is_not(make: Any) -> None:
    h = make(script=[[call("c1", "t_read", {"definition": {}}), call("c2", "no_such_tool", {"a": 1}), END_CALLS],
                     [call("c3", "t_read", {"definition": {}}), call("c4", "no_such_tool", {"a": 1}), END_CALLS], [OK_TEXT, END_STOP]])
    conv = await run_turn(h, "go")
    results = [m["result"] for m in await h.messages(conv["id"]) if m["role"] == "tool"]
    assert [r["callId"] for r in results] == ["c1", "c2", "c3", "c4"]
    assert results[0]["text"].startswith("Invalid arguments for tool t_read:")
    assert results[2]["text"] == f"You already made this exact call in this turn and it failed with: {results[0]['text']}. Change the arguments, use another tool, or tell the person what is missing."
    assert results[3]["text"] == "You already made this exact call in this turn and it failed with: Unknown tool. Change the arguments, use another tool, or tell the person what is missing."
    assert all(r["isError"] for r in results)
    d = make(script=[[call("d1", "t_change", {"v": "1"}), END_CALLS], [call("d2", "t_change", {"v": "1"}), END_CALLS]])
    dc = await run_turn(d, "go")
    await d.runner.decide(dc["id"], (await d.approval_of(dc["id"], "d1"))["id"], d.caller, {"decision": "deny"})
    await d.runner.idle(dc["id"])
    assert await d.approval_of(dc["id"], "d2") is not None


async def test_a_failed_built_in_call_is_not_run_again_either(make: Any) -> None:
    h = make(script=[[call("c1", "guide_read", {"topic": "nope"}), END_CALLS], [call("c2", "guide_read", {"topic": "nope"}), END_CALLS], [OK_TEXT, END_STOP]])
    conv = await run_turn(h, "go")
    results = [m["result"] for m in await h.messages(conv["id"]) if m["role"] == "tool"]
    assert "You already made this exact call in this turn and it failed with: Unknown topic: nope" in results[1]["text"]


async def test_an_empty_answer_gets_one_more_step_with_a_note_that_is_not_stored(make: Any) -> None:
    h = make(script=[[call("c1", "t_read"), END_CALLS], [END_STOP], [{"type": "text", "delta": "Here it is."}, END_STOP]])
    conv = await run_turn(h, "go")
    requests = h.provider.requests
    assert len(requests) == 3
    assert requests[2]["messages"][-1] == {"role": "user", "parts": [{"kind": "text", "text": "Your last step had no answer and no tool call. If the tool you need is not in your list, call tools_search with its name now. Otherwise call the tool, or write the answer for the person."}]}
    assert "Your last step had no answer" not in json.dumps(requests[1]["messages"])
    stored = await h.messages(conv["id"])
    assert "Your last step had no answer" not in json.dumps(stored)
    assert len([m for m in stored if m["role"] == "user"]) == 1
    assert "Here it is." in json.dumps(stored[-1])
    assert (await h.done_of(conv["id"]))["status"] == "completed"


async def test_two_empty_answers_end_the_turn_with_a_visible_text(make: Any) -> None:
    h = make(script=[[END_STOP], [END_STOP]])
    conv = await run_turn(h, "go")
    last = (await h.messages(conv["id"]))[-1]
    assert last["role"] == "assistant" and last["parts"] == [{"kind": "text", "text": "The model returned no answer. Ask again or rephrase the request."}]
    assert (await h.done_of(conv["id"]))["status"] == "completed"
    assert len(h.provider.requests) == 2


async def test_the_extra_step_counts_toward_max_steps(make: Any) -> None:
    h = make(settings={"maxSteps": 1}, script=[[END_STOP], [{"type": "text", "delta": "x"}, END_STOP]])
    conv = await run_turn(h, "go")
    assert (await h.done_of(conv["id"]))["status"] == "limit"
    assert len(h.provider.requests) == 1


# ---- wave V: the preload runs once per turn and never evicts, hidden tools are never loaded ---------------------------------------------------------------------

async def test_the_preload_runs_once_when_a_message_starts_the_turn_not_when_an_approval_resumes_it(make: Any) -> None:
    # t_change is not in the first list: the first call loads it, the second asks for the approval
    h = make(extra_tools=50, script=[[call("c0", "t_change", {"v": "1"}), END_CALLS], [call("c1", "t_change", {"v": "1"}), END_CALLS], [OK_TEXT, END_STOP]])
    conv = await run_turn(h, "Run the tool 30 for me")
    assert "f_30" in (await h.store.conversations.get(conv["id"]))["loadedTools"]
    # what the model loaded and lost since is not put back by the resumed turn
    await h.store.conversations.update(conv["id"], {"loadedTools": []})
    await h.runner.decide(conv["id"], (await h.approval_of(conv["id"], "c1"))["id"], h.caller, {"decision": "approve"})
    await h.runner.idle(conv["id"])
    assert (await h.store.conversations.get(conv["id"]))["loadedTools"] == []


async def test_the_preload_never_pushes_a_tool_out_at_the_cap_and_appends_below_it(make: Any) -> None:
    loaded = [f"f_{i:02d}" for i in range(1, 30)] + [f"f_{i:02d}" for i in range(31, 42)]
    assert len(loaded) == 40
    h = make(extra_tools=50, script=[[OK_TEXT, END_STOP]])
    conv = await h.conversation(loadedTools=list(loaded))
    await h.runner.send(conv["id"], h.caller, message("Run the tool 30 for me"))
    await h.runner.idle(conv["id"])
    assert (await h.store.conversations.get(conv["id"]))["loadedTools"] == loaded
    room = make(extra_tools=50, script=[[OK_TEXT, END_STOP]])
    c2 = await room.conversation(loadedTools=loaded[:38])
    await room.runner.send(c2["id"], room.caller, message("Run the tool 30 for me"))
    await room.runner.idle(c2["id"])
    assert (await room.store.conversations.get(c2["id"]))["loadedTools"] == [*loaded[:38], "f_30"]


async def test_a_hidden_tool_is_never_preloaded_nor_loaded_by_a_call_it_is_an_unknown_tool(make: Any) -> None:
    from qodalis_server.mcp import McpTool, object_schema

    def mk(name: str) -> McpTool:
        async def run(_a: Any, _c: Any) -> Any:
            return _text("ran")

        return McpTool(name=name, description=f"The {name} of the vault secret", input_schema=object_schema({}, []), call=run, annotations={"readOnlyHint": True})

    guide = [{"topic": "vault", "title": "Vault", "text": "Call vault_peek, secret_list and vault_names."}]

    def wrap(real: Any) -> Any:
        class Hiding:
            async def list(self, caller: Any) -> list[dict[str, Any]]:
                return [t for t in await real.list(caller) if t["name"] != "vault_peek"]

            def __getattr__(self, name: str) -> Any:
                return getattr(real, name)

        return Hiding()

    h = make(extra_tools=50, extra_providers=[FakeToolProvider("vault", [mk("vault_peek"), mk("secret_list"), mk("vault_names")])], guide=guide, wrap_tools=wrap,
             settings={"tools": ["f_*", "vault_*", "secret_*", "server_info"], "exclude": ["secret_list"]},
             script=[[call("c1", "secret_list"), call("c2", "vault_peek"), END_CALLS], [OK_TEXT, END_STOP]])
    conv = await run_turn(h, "Look in the vault for the secret")
    loaded = (await h.store.conversations.get(conv["id"]))["loadedTools"]
    assert "vault_names" in loaded and "secret_list" not in loaded and "vault_peek" not in loaded
    for r in h.provider.requests:
        assert not {"secret_list", "vault_peek"} & {t["name"] for t in r["tools"]}
    results = [m["result"] for m in await h.messages(conv["id"]) if m["role"] == "tool"]
    assert [(r["callId"], r["isError"], r["text"]) for r in results] == [("c1", True, "Unknown tool"), ("c2", True, "Unknown tool")]
    assert (await h.store.conversations.get(conv["id"]))["loadedTools"] == loaded
