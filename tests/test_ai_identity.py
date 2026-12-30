"""Who a turn runs as (spec 4.3): the stored identity, asked again before every model call and tool call; an approved call is checked again when it
runs (Review Focus 5).  Ported from Node ``ai-identity.test.ts``."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Optional

import pytest

from qodalis_server_ai.identity import UNREVALIDATED_MS, AiIdentity

from .ai_helpers import END_CALLS, END_STOP, Harness, call, failure, message, sentences, text, tool_results

SENTENCES = sentences()
ANON = {"userId": "anonymous", "userName": "Anonymous administrator", "permissions": ["*"]}


def session(**over: Any) -> dict[str, Any]:
    return {k: v for k, v in {"userId": "u1", "userName": "Ann", "sessionId": "s1", "permissions": ["*"], **over}.items() if v is not None}


def now() -> datetime:
    return datetime.now(timezone.utc)


class FakeAuth:
    """A stand-in for the users plugin: ``state['next']`` is what revalidation gives now."""

    protect_server = True

    def __init__(self, state: dict[str, Any]) -> None:
        self.state = state

    async def revalidate(self, context: dict[str, Any]) -> Optional[dict[str, Any]]:
        self.state["asked"] = self.state.get("asked", 0) + 1
        return self.state["next"]


class Blind:
    """An auth provider that cannot revalidate."""

    def __init__(self, protect_server: bool = True) -> None:
        self.protect_server = protect_server


class Limited:
    """The real tool service as a person with these permissions sees it: a tool is theirs when its name is among the permissions.  ``after`` runs after each call."""

    def __init__(self, real: Any, after: Optional[Callable[[str], None]] = None, validate: Optional[Callable[[], Optional[str]]] = None,
                 list_filter: Optional[Callable[[str], bool]] = None, on_preview: Optional[Callable[[], None]] = None) -> None:
        self.real, self.after, self._validate, self.list_filter, self.on_preview = real, after, validate, list_filter, on_preview

    @staticmethod
    def mine(caller: dict[str, Any], name: str) -> bool:
        return "*" in caller["permissions"] or name in caller["permissions"]

    async def list(self, caller: Any) -> list[dict[str, Any]]:
        return [t for t in await self.real.list(caller) if self.mine(caller, t["name"]) and (self.list_filter is None or self.list_filter(t["name"]))]

    async def classify(self, caller: Any, name: str, args: Any) -> str:
        return await self.real.classify(caller, name, args)

    async def validate(self, caller: Any, name: str, args: Any) -> Optional[str]:
        problem = self._validate() if self._validate else None
        return problem if problem is not None else await self.real.validate(caller, name, args)

    async def preview(self, caller: Any, name: str, args: Any, signal: Any = None) -> Any:
        if self.on_preview:
            self.on_preview()
        return await self.real.preview(caller, name, args, signal)

    async def call(self, caller: Any, name: str, args: Any, **options: Any) -> dict[str, Any]:
        result = await self.real.call(caller, name, args, **options)
        if self.after:
            self.after(name)
        return result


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


T0 = datetime(2026, 12, 30, 10, tzinfo=timezone.utc)


def at(minutes: float) -> Callable[[], datetime]:
    return lambda: T0 + timedelta(minutes=minutes)


class TestAiIdentity:
    __test__ = True

    def test_stores_the_context_as_the_request_had_it_and_the_time(self) -> None:
        identity = AiIdentity(anonymous=lambda: ANON, now=at(0))
        context = session(groups=["ops"], serverAccess=True, tokenId="t1", permissions=["a:b", "c:*"])
        stored = identity.capture(context)
        assert stored == {"context": context, "at": "2026-12-30T10:00:00.000Z"}
        # A copy: what the request later does to its context does not change the stored one
        context["permissions"].append("x:y")
        assert stored["context"]["permissions"] == ["a:b", "c:*"]

    async def test_an_auth_without_revalidate_works_at_14_minutes_and_ends_at_16(self) -> None:
        auth = Blind()
        stored = AiIdentity(auth=auth, anonymous=lambda: ANON, now=at(0)).capture(session())
        assert UNREVALIDATED_MS == 15 * 60_000
        assert (await AiIdentity(auth=auth, anonymous=lambda: ANON, now=at(14)).current(stored))["userId"] == "u1"
        assert await AiIdentity(auth=auth, anonymous=lambda: ANON, now=at(16)).current(stored) is None

    async def test_a_host_adapter_identity_is_not_revalidated_and_follows_the_same_15_minutes(self) -> None:
        state: dict[str, Any] = {"next": session(), "asked": 0}
        auth = FakeAuth(state)
        stored = AiIdentity(auth=auth, anonymous=lambda: ANON, now=at(0)).capture(session(sessionId=None))
        assert await AiIdentity(auth=auth, anonymous=lambda: ANON, now=at(14)).current(stored) is not None
        assert await AiIdentity(auth=auth, anonymous=lambda: ANON, now=at(16)).current(stored) is None
        assert state["asked"] == 0

    async def test_with_revalidate_the_answer_is_the_person_now_fresh_permissions_or_nothing(self) -> None:
        state: dict[str, Any] = {"next": session(permissions=["t_read"])}
        identity = AiIdentity(auth=FakeAuth(state), anonymous=lambda: ANON, now=at(0))
        stored = identity.capture(session())
        assert (await identity.current(stored))["permissions"] == ["t_read"]
        # Long after the person's last request: a session that is still valid is still the person
        assert await AiIdentity(auth=FakeAuth(state), anonymous=lambda: ANON, now=at(600)).current(stored) is not None
        state["next"] = None
        assert await identity.current(stored) is None
        # An account that lost the server access permission is gone too
        state["next"] = session(serverAccess=False)
        assert await identity.current(stored) is None

    async def test_an_api_token_context_is_accepted_and_asked_again_by_its_token(self) -> None:
        state: dict[str, Any] = {"next": session(sessionId=None, tokenId="tok1", permissions=["t_read"])}
        identity = AiIdentity(auth=FakeAuth(state), anonymous=lambda: ANON, now=at(0))
        stored = identity.capture(session(sessionId=None, tokenId="tok1", permissions=["t_read"]))
        assert (await identity.current(stored))["tokenId"] == "tok1"
        state["next"] = None  # revoked
        assert await identity.current(stored) is None

    async def test_no_auth_provider_the_anonymous_administrator_owns_the_conversation_however_long_ago(self) -> None:
        stored = AiIdentity(anonymous=lambda: ANON, now=at(0)).capture(None)
        assert stored["context"] == ANON
        later = AiIdentity(anonymous=lambda: ANON, now=at(60 * 24))
        current = await later.current(stored)
        assert dict(current) == ANON and AiIdentity.is_open(current)

    async def test_an_auth_that_protects_nothing_still_has_real_sessions_they_are_revalidated(self) -> None:
        state: dict[str, Any] = {"next": session(permissions=["t_read"])}

        class Guard(FakeAuth):
            protect_server = False

        identity = AiIdentity(auth=Guard(state), anonymous=lambda: ANON, now=at(0))
        stored = identity.capture(session())
        assert (await identity.current(stored))["permissions"] == ["t_read"]
        state["next"] = None
        assert await identity.current(stored) is None
        # Without a way to ask, the 15 minutes apply
        assert await AiIdentity(auth=Blind(False), anonymous=lambda: ANON, now=at(16)).current(stored) is None


# ---- a turn runs as the stored identity -----------------------------------------------------------------------------------------------------------


async def test_the_conversation_stores_the_context_of_the_request_replaced_by_each_request(make: Any) -> None:
    h = make(script=[[text("a"), END_STOP], [text("b"), END_STOP]])
    conv = await h.conversation()
    await h.runner.send(conv["id"], session(groups=["ops"], permissions=["*"]), message("one"))
    await h.runner.idle(conv["id"])
    stored = (await h.store.conversations.get(conv["id"]))["auth"]["context"]
    assert (stored["userId"], stored["groups"], stored["sessionId"]) == ("u1", ["ops"], "s1")
    await h.runner.send(conv["id"], session(sessionId="s2"), message("two"))
    await h.runner.idle(conv["id"])
    assert (await h.store.conversations.get(conv["id"]))["auth"]["context"]["sessionId"] == "s2"


async def test_permissions_removed_between_two_tool_calls_the_second_call_is_an_unknown_tool_error(make: Any) -> None:
    state: dict[str, Any] = {"next": session(permissions=["t_read"])}
    h = make(caller=session(permissions=["t_read"]), identity=AiIdentity(auth=FakeAuth(state), anonymous=lambda: ANON, now=now),
             wrap_tools=lambda real: Limited(real, after=lambda _tool: state.update(next=session(permissions=[]))),
             script=[[call("c1", "t_read", {"q": "a"}), call("c2", "t_read", {"q": "b"}), END_CALLS], [text("done"), END_STOP]])
    conv = await h.conversation()
    await h.runner.send(conv["id"], h.caller, message("go"))
    await h.runner.idle(conv["id"])
    assert [(r["callId"], r["isError"], r["text"]) for r in await tool_results(h, conv["id"])] == [("c1", False, "read:a"), ("c2", True, "Unknown tool")]
    assert [c["tool"] for c in h.log.calls] == ["t_read"]
    assert (await h.done_of(conv["id"]))["status"] == "completed"


async def test_revalidate_returning_nothing_ends_identity_ended_keeps_pending_approvals_and_continue_runs_on(make: Any) -> None:
    state: dict[str, Any] = {"next": session()}
    # The person signs out while the first call (which needs approval) waits and the second has not been looked at yet
    h = make(identity=AiIdentity(auth=FakeAuth(state), anonymous=lambda: ANON, now=now), wrap_tools=lambda real: Limited(real, on_preview=lambda: state.update(next=None)),
             script=[[call("c1", "t_change", {"v": "1"}), call("c2", "t_read", {"q": "z"}), END_CALLS], [text("all done"), END_STOP]])
    conv = await h.conversation()
    await h.runner.send(conv["id"], session(), message("go"))
    await h.runner.idle(conv["id"])
    done = await h.done_of(conv["id"])
    assert (done["status"], done["code"]) == ("error", "identity_ended")
    assert (await h.store.conversations.get(conv["id"]))["status"] == "interrupted"
    approval = await h.approval_of(conv["id"], "c1")
    assert approval["status"] == "pending"
    # The call nobody decided is closed; the one that waits for the person is not
    assert [r["callId"] for r in await tool_results(h, conv["id"])] == ["c2"]
    assert h.log.calls == []
    # The person comes back, approves, and continues: the approved call runs as the person now and the model goes on
    state["next"] = session()
    await h.runner.decide(conv["id"], approval["id"], session(), {"decision": "approve"})
    assert (await h.store.conversations.get(conv["id"]))["status"] == "interrupted"
    await h.runner.continue_(conv["id"], session())
    await h.runner.idle(conv["id"])
    assert [c["tool"] for c in h.log.calls] == ["t_change"]
    assert [(r["callId"], r["text"]) for r in await tool_results(h, conv["id"])] == [("c2", SENTENCES["identityEndedCall"]), ("c1", "changed:1")]
    assert (await h.done_of(conv["id"]))["status"] == "completed"
    assert (await h.store.conversations.get(conv["id"]))["status"] == "idle"


async def test_an_identity_that_ends_before_the_model_call_stops_the_turn_the_same_way_and_continue_runs_it_on(make: Any) -> None:
    state: dict[str, Any] = {"next": session()}
    h = make(identity=AiIdentity(auth=FakeAuth(state), anonymous=lambda: ANON, now=now), wrap_tools=lambda real: Limited(real, after=lambda _tool: state.update(next=None)),
             script=[[call("c1", "t_read", {"q": "a"}), END_CALLS], [text("back"), END_STOP]])
    conv = await h.conversation()
    await h.runner.send(conv["id"], session(), message("go"))
    await h.runner.idle(conv["id"])
    done = await h.done_of(conv["id"])
    assert (done["status"], done["code"]) == ("error", "identity_ended")
    assert len(h.provider.requests) == 1
    # Without a fresh identity there is nothing to continue as: the next request brings one
    state["next"] = session()
    await h.runner.continue_(conv["id"], session())
    await h.runner.idle(conv["id"])
    assert (await h.done_of(conv["id"]))["status"] == "completed"
    assert len(h.provider.requests) == 2
    # A conversation that is not interrupted has nothing to continue
    assert (await failure(h.runner.continue_(conv["id"], session()))).code == "bad_request"


async def test_an_auth_without_revalidate_the_turn_goes_on_at_14_minutes_and_stops_at_16_after_the_last_request(make: Any) -> None:
    minutes = [0.0]

    def clock() -> datetime:
        return T0 + timedelta(minutes=minutes[0])

    h = make(now=clock, identity=AiIdentity(auth=Blind(), anonymous=lambda: ANON, now=clock),
             wrap_tools=lambda real: Limited(real, after=lambda _tool: minutes.__setitem__(0, minutes[0] + 14)),
             script=[[call("c1", "t_read"), END_CALLS], [call("c2", "t_read"), END_CALLS], [text("never"), END_STOP]])
    conv = await h.conversation()
    await h.runner.send(conv["id"], session(), message("go"))
    await h.runner.idle(conv["id"])
    # c1 ran at minute 0 (the clock then reads 14: the second model call and c2 are still within 15), c2 ran, the clock reads 28: over
    assert [c["tool"] for c in h.log.calls] == ["t_read", "t_read"]
    assert (await h.done_of(conv["id"]))["code"] == "identity_ended"
    assert len(h.provider.requests) == 2


async def test_no_auth_provider_the_turn_runs_for_the_anonymous_administrator_with_no_caller_for_the_tools(make: Any) -> None:
    h = make(script=[[call("c1", "t_change", {"v": "1"}), END_CALLS], [text("ok"), END_STOP]])
    conv = await h.conversation(userId="anonymous", userName="Anonymous administrator")
    admin = dict(ANON)
    await h.runner.send(conv["id"], admin, message("go"))
    await h.runner.idle(conv["id"])
    await h.runner.decide(conv["id"], (await h.approval_of(conv["id"], "c1"))["id"], admin, {"decision": "approve"})
    await h.runner.idle(conv["id"])
    assert [c["tool"] for c in h.log.calls] == ["t_change"]
    # An open identity calls tools with no caller: no person is behind it
    assert h.log.calls[0]["hasCaller"] is False
    assert (await h.done_of(conv["id"]))["status"] == "completed"


# ---- an approved call is checked again when it runs (review focus 5) ------------------------------------------------------------------------------


async def approved_with(make: Any, **options: Any) -> tuple[Harness, dict[str, Any], dict[str, Any]]:
    h = make(script=[[call("c1", "t_change", {"v": "x"}), END_CALLS], [text("went on"), END_STOP]], **options)
    conv = await h.conversation()
    await h.runner.send(conv["id"], h.caller, message("go"))
    await h.runner.idle(conv["id"])
    return h, conv, await h.approval_of(conv["id"], "c1")


async def test_the_tool_was_unregistered_after_the_approval_an_error_result_nothing_runs_and_the_turn_continues(make: Any) -> None:
    gone: set[str] = set()
    h, conv, approval = await approved_with(make, wrap_tools=lambda real: Limited(real, list_filter=lambda name: name not in gone))
    gone.add("t_change")
    await h.runner.decide(conv["id"], approval["id"], h.caller, {"decision": "approve"})
    await h.runner.idle(conv["id"])
    first = (await tool_results(h, conv["id"]))[0]
    assert (first["callId"], first["isError"], first["text"]) == ("c1", True, "Unknown tool")
    assert h.log.calls == []
    assert (await h.done_of(conv["id"]))["status"] == "completed"


async def test_the_schema_changed_so_the_stored_arguments_fail_an_error_result_naming_the_property(make: Any) -> None:
    schema: list[Optional[str]] = [None]
    h, conv, approval = await approved_with(make, wrap_tools=lambda real: Limited(real, validate=lambda: schema[0]))
    schema[0] = "property count is required"
    await h.runner.decide(conv["id"], approval["id"], h.caller, {"decision": "approve"})
    await h.runner.idle(conv["id"])
    first = (await tool_results(h, conv["id"]))[0]
    assert (first["callId"], first["isError"], first["text"]) == ("c1", True, "Invalid arguments for tool t_change: property count is required")
    assert h.log.calls == []
    assert (await h.done_of(conv["id"]))["status"] == "completed"


async def test_the_person_lost_the_tool_permission_after_the_approval_the_same_as_unknown_tool(make: Any) -> None:
    state: dict[str, Any] = {"next": session(permissions=["t_change"])}
    caller = session(permissions=["t_change"])
    h, conv, approval = await approved_with(make, caller=caller, identity=AiIdentity(auth=FakeAuth(state), anonymous=lambda: ANON, now=now), wrap_tools=lambda real: Limited(real))
    state["next"] = session(permissions=["t_read"])
    await h.runner.decide(conv["id"], approval["id"], caller, {"decision": "approve"})
    await h.runner.idle(conv["id"])
    first = (await tool_results(h, conv["id"]))[0]
    assert (first["callId"], first["isError"], first["text"]) == ("c1", True, "Unknown tool")
    assert h.log.calls == []
    assert (await h.done_of(conv["id"]))["status"] == "completed"


# ---- the commands a conversation started ----------------------------------------------------------------------------------------------------------


async def test_the_commands_a_conversation_started_stop_with_identity_ended_and_are_left_alone_when_a_turn_ends_plainly(make: Any) -> None:
    stopped: list[dict[str, Any]] = []

    class Shell:
        async def stop_started_by(self, origin: dict[str, Any]) -> int:
            stopped.append(origin)
            return 1

    state: dict[str, Any] = {"next": session()}
    h = make(shell=Shell(), identity=AiIdentity(auth=FakeAuth(state), anonymous=lambda: ANON, now=now), wrap_tools=lambda real: Limited(real, after=lambda _tool: state.update(next=None)),
             script=[[call("c1", "t_read"), END_CALLS], [text("x"), END_STOP]])
    conv = await h.conversation()
    await h.runner.send(conv["id"], session(), message("go"))
    await h.runner.idle(conv["id"])
    assert stopped == [{"kind": "ai", "id": conv["id"]}]
    h2 = make(shell=Shell(), script=[[text("fine"), END_STOP]])
    c2 = await h2.conversation()
    await h2.runner.send(c2["id"], h2.caller, message("go"))
    await h2.runner.idle(c2["id"])
    assert len(stopped) == 1
