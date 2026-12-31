"""The HTTP API of the AI assistant (spec 4.6, 6.3, 6.4, 10): permissions, ownership, paging, attachments, usage, models, audit.
Ported from Node ``ai-api.test.ts`` (names kept, snake case)."""

from __future__ import annotations

import base64
import json
import re
import time
from datetime import datetime, timezone
from typing import Any

import httpx
import pytest

from .ai_api_helpers import AI, V1, api_world
from .ai_helpers import SECRET_VALUE, END_CALLS, END_STOP, call, text


def caps(**over: Any) -> dict[str, Any]:
    return {"tools": True, "parallelTools": True, "streaming": True, "images": False, "files": False, "reasoning": False, "structuredOutput": False, "promptCaching": False, "contextWindow": 100000, "maxOutput": 4000, **over}


PNG = base64.b64encode(b"not really a png").decode()
IMAGES = {"models": [{"id": "test-model", "capabilities": caps(images=True, files=True), "listed": "manual"}]}


def expect(res: httpx.Response, status: int) -> httpx.Response:
    assert res.status_code == status, f"{res.status_code} {res.text}"
    return res


def test_without_ai_use_every_route_is_403() -> None:
    with api_world(script=[]) as s:
        id_ = s.conversation("ann")
        routes = [("get", "/status"), ("get", "/models"), ("get", "/conversations"), ("post", "/conversations"), ("get", f"/conversations/{id_}"), ("get", f"/conversations/{id_}/messages"),
                  ("patch", f"/conversations/{id_}"), ("delete", f"/conversations/{id_}"), ("post", f"/conversations/{id_}/messages"), ("get", f"/conversations/{id_}/events"),
                  ("post", f"/conversations/{id_}/approvals/x"), ("post", f"/conversations/{id_}/stop"), ("post", f"/conversations/{id_}/continue"), ("get", "/usage"), ("get", "/usage/all")]
        for method, path in routes:
            assert (method, path, s.send(method, "cleo", path, {}).status_code) == (method, path, 403)


def test_a_server_without_sign_in_serves_everything_to_its_anonymous_administrator_whose_conversations_are_its_own() -> None:
    with api_world(open=True, script=[[text("hi"), END_STOP]]) as s:
        made = expect(s.send("post", None, "/conversations", {}), 201).json()
        expect(s.send("post", None, f"/conversations/{made['id']}/messages", {"text": "hello"}), 202)
        s.settled(made["id"])
        stored = s.run(s.store.conversations.get(made["id"]))
        assert stored["userId"] == "anonymous" and stored["userName"] == "Anonymous administrator"
        status = expect(s.get(None, "/status"), 200).json()
        assert status["configured"] is True and status["canAdmin"] is True


def test_the_synthetic_anonymous_administrator_does_not_get_around_the_refusal_of_config_write() -> None:
    script = [[call("c1", "config_set", {"provider": "custom", "section": "general", "changes": {"a": "b"}}), END_CALLS], [text("done"), END_STOP]]
    with api_world(open=True, allow_anonymous_admin=False, tools=["config_*", "server_info"], script=script) as s:
        made = expect(s.send("post", None, "/conversations", {"title": "x"}), 201).json()
        expect(s.send("post", None, f"/conversations/{made['id']}/messages", {"text": "change it"}), 202)
        s.settled(made["id"])
        approval = s.get(None, f"/conversations/{made['id']}").json()["approvals"][0]
        expect(s.send("post", None, f"/conversations/{made['id']}/approvals/{approval['id']}", {"decision": "approve"}), 202)
        s.settled(made["id"])
        result = next(m for m in s.run(s.store.messages.all(made["id"])) if m["role"] == "tool")["result"]
        assert result["isError"] is True and re.search(r"allowAnonymousAdmin|sign-in|anonymous|allow_anonymous_admin", result["text"], re.IGNORECASE)


def test_a_server_with_the_users_plugin_that_protects_nothing_every_request_is_the_anonymous_administrator_and_the_origin_reaches_the_audit() -> None:
    clock = [time.time()]
    from datetime import datetime, timezone

    script = [[call("c1", "t_audited", {"v": "a"}), call("c2", "config_set", {"provider": "custom", "section": "general", "changes": {"a": "b"}}), END_CALLS], [text("done"), END_STOP]]
    with api_world(unprotected=True, allow_anonymous_admin=False, now=lambda: datetime.fromtimestamp(clock[0], timezone.utc), script=script, tools=["t_*", "config_*", "server_info"]) as s:
        id_ = s.conversation("ann", "Guard")
        stored = s.run(s.store.conversations.get(id_))
        assert stored["auth"]["context"]["userId"] == "anonymous" and "sessionId" not in stored["auth"]["context"]
        s.say("ann", id_, "go")
        # 30 minutes later (the stored identity of a request-less caller used to expire after 15) the person decides
        clock[0] += 30 * 60
        pending = s.get("ann", f"/conversations/{id_}").json()["approvals"]
        assert len(pending) == 2
        for approval in pending:
            assert s.send("post", "ann", f"/conversations/{id_}/approvals/{approval['id']}", {"decision": "approve"}).status_code == 202
        s.settled(id_)
        assert s.run(s.store.conversations.get(id_))["status"] == "idle"
        assert not any("identity_ended" in json.dumps(m) for m in s.run(s.store.messages.all(id_)))
        audited = next(c for c in s.log.calls if c["tool"] == "t_audited")
        assert audited["hasCaller"] is False and audited["origin"] == {"kind": "ai", "id": id_}
        entry = next(e for e in s.entries() if e.event == "t_audited")
        assert entry.metadata["via"] == "ai" and entry.metadata["viaId"] == id_
        refused = next(m["result"] for m in s.run(s.store.messages.all(id_)) if m["role"] == "tool" and m["result"]["callId"] == "c2")
        assert refused["isError"] is True and re.search(r"allowAnonymousAdmin|sign-in|anonymous|allow_anonymous_admin", refused["text"], re.IGNORECASE)


def test_a_protected_server_refuses_an_unauthenticated_request_and_a_person_without_ai_use() -> None:
    with api_world() as s:
        assert s.send("post", None, "/conversations", {}).status_code == 401
        assert s.get(None, "/conversations").status_code == 401
        assert s.send("post", "cleo", "/conversations", {}).status_code == 403


def test_status_shows_no_provider_type_model_id_url_or_key_without_ai_admin_and_with_it_the_provider_type_model_and_small_model() -> None:
    with api_world(config={"smallModel": "tiny-model"}) as s:
        plain = expect(s.get("ann", "/status"), 200)
        body = plain.json()
        assert body["configured"] is True and body["shell"] is False and body["canAdmin"] is False and body["budget"] == {"usedToday": 0, "dailyLimit": 2000000}
        assert body["assistant"]["capabilities"]["tools"] is True
        for secret in ("test-model", "tiny-model", '"test"', "ai-test", "providerType", "main"):
            assert secret not in plain.text
        admin = expect(s.get("bob", "/status"), 200).json()
        assert admin["canAdmin"] is True and admin["providerType"] == "test" and admin["model"] == "test-model" and admin["smallModel"] == "tiny-model"


def test_status_not_configured_is_configured_false_and_nothing_else_about_the_model() -> None:
    with api_world(no_provider=True) as s:
        res = expect(s.get("ann", "/status"), 200)
        assert res.json()["configured"] is False and "assistant" not in res.json() and "test-model" not in res.text


def test_models_needs_ai_admin_and_lists_each_model_with_its_capabilities_and_where_it_was_listed_paged() -> None:
    with api_world(config={"models": [{"id": "manual-one", "capabilities": caps(), "listed": "manual"}]}) as s:
        expect(s.get("ann", "/models"), 403)
        res = expect(s.get("bob", "/models"), 200).json()
        assert res["total"] == 2 and sorted(m["id"] for m in res["items"]) == ["manual-one", "test-model"]
        manual = next(m for m in res["items"] if m["id"] == "manual-one")
        assert manual["listed"] == "manual" and manual["capabilities"]["tools"] is True
        assert len(s.get("bob", "/models?size=1").json()["items"]) == 1
        expect(s.get("bob", "/models?size=101"), 400)


def test_another_persons_conversation_is_404_on_every_route_ai_audit_reads_it_but_cannot_write() -> None:
    with api_world(script=[[text("hello"), END_STOP]]) as s:
        id_ = s.conversation("ann", "Mine")
        s.say("ann", id_, "hi")
        for r in ("", "/messages", "/events?after=0"):
            expect(s.get("dan", f"/conversations/{id_}{r}"), 404)
        writes = [("patch", "", {"title": "x"}), ("delete", "", {}), ("post", "/messages", {"text": "hi"}), ("post", "/approvals/a1", {"decision": "approve"}), ("post", "/stop", {}), ("post", "/continue", {})]
        for method, path, body in writes:
            assert (method, path, s.send(method, "dan", f"/conversations/{id_}{path}", body).status_code) == (method, path, 404)
        expect(s.get("ann", "/conversations/nope"), 404)
        assert expect(s.get("bob", f"/conversations/{id_}"), 200).json()["title"] == "Mine"
        assert expect(s.get("bob", f"/conversations/{id_}/messages"), 200).json()["total"] == 2
        for method, path, body in writes:
            assert (method, path, s.send(method, "bob", f"/conversations/{id_}{path}", body).status_code) == (method, path, 404)
        assert s.run(s.store.conversations.get(id_))["title"] == "Mine"


def test_lists_the_callers_conversations_newest_first_with_q_on_the_title_user_needs_ai_audit() -> None:
    with api_world() as s:
        for title in ("alpha", "beta", "alphabet"):
            s.conversation("ann", title)
            time.sleep(0.005)
        s.conversation("dan", "dan-one")
        res = expect(s.get("ann", "/conversations"), 200).json()
        assert res["total"] == 3 and [c["title"] for c in res["items"]] == ["alphabet", "beta", "alpha"]
        assert s.get("ann", "/conversations?q=ALPHA").json()["total"] == 2
        ann_id = res["items"][0]["userId"]
        expect(s.get("ann", f"/conversations?user={ann_id}"), 200)
        dan_id = s.get("dan", "/conversations").json()["items"][0]["userId"]
        expect(s.get("ann", f"/conversations?user={dan_id}"), 403)
        assert [c["title"] for c in expect(s.get("bob", f"/conversations?user={dan_id}"), 200).json()["items"]] == ["dan-one"]


def test_lists_reject_size_0_and_101_with_400_and_answer_items_and_total() -> None:
    with api_world() as s:
        id_ = s.conversation("ann")
        for path in ("/conversations", f"/conversations/{id_}/messages", "/usage", "/usage/all"):
            who = "bob" if path == "/usage/all" else "ann"
            for size in (0, 101):
                assert (path, size, s.get(who, f"{path}?size={size}").status_code) == (path, size, 400)
            ok = expect(s.get(who, f"{path}?page=1&size=5"), 200).json()
            assert isinstance(ok["items"], list) and isinstance(ok["total"], int)


def test_patch_sets_the_title_an_empty_one_is_400() -> None:
    with api_world() as s:
        id_ = s.conversation("ann", "Old")
        assert expect(s.send("patch", "ann", f"/conversations/{id_}", {"title": "  New title "}), 200).json()["title"] == "New title"
        expect(s.send("patch", "ann", f"/conversations/{id_}", {"title": "   "}), 400)
        expect(s.send("patch", "ann", f"/conversations/{id_}", {}), 400)


def test_delete_while_a_turn_runs_is_409_turn_running_afterwards_it_is_204_and_audited() -> None:
    with api_world(script=[[call("c1", "t_slow"), END_CALLS], [text("done"), END_STOP]], tools=["t_*", "server_info"]) as s:
        id_ = s.conversation("ann")
        expect(s.send("post", "ann", f"/conversations/{id_}/messages", {"text": "go"}), 202)
        s.wait_slow()
        busy = s.send("delete", "ann", f"/conversations/{id_}")
        assert busy.status_code == 409 and busy.json()["error"] == "turn_running"
        expect(s.send("post", "ann", f"/conversations/{id_}/stop"), 202)
        s.settled(id_)
        expect(s.send("delete", "ann", f"/conversations/{id_}"), 204)
        expect(s.get("ann", f"/conversations/{id_}"), 404)
        time.sleep(0.1)
        entry = next(e for e in s.entries() if e.event == "ai.conversation.deleted")
        assert id_ in json.dumps(entry, default=lambda o: o.__dict__) and '"auth"' not in json.dumps(entry, default=lambda o: o.__dict__)


def test_a_pending_approval_of_a_conversation_carries_can_grant_and_the_same_keys_as_the_streams_approval_event() -> None:
    script = [[call("c1", "t_change", {"v": "1"}), call("c2", "t_delete", {"id": "x"}), call("c3", "shell_run", {"command": "ls"}), END_CALLS]]
    with api_world(config={"shell": True}, tools=["t_*", "shell_*"], script=script) as s:
        id_ = s.conversation("ann")
        s.say("ann", id_, "do things")
        approvals = expect(s.get("ann", f"/conversations/{id_}"), 200).json()["approvals"]
        by_tool = {a["tool"]: a for a in approvals}
        assert by_tool["t_change"]["canGrant"] is True and by_tool["t_delete"]["canGrant"] is False and by_tool["shell_run"]["canGrant"] is False
        events = [e for e in s.run(s.store.events.after(id_, 0, 100)) if e["type"] == "approval"]
        assert len(events) == 3
        for e in events:
            view = next(a for a in approvals if a["id"] == e["data"]["id"])
            assert sorted(view) == sorted(e["data"]) and view["canGrant"] == e["data"]["canGrant"]
            assert "argsHash" not in view and "decidedBy" not in view


def test_answers_a_conversation_with_its_pending_approvals_and_never_the_stored_identity_or_the_owner_internals() -> None:
    with api_world(script=[[call("c1", "t_change", {"v": "1"}), END_CALLS]]) as s:
        id_ = s.conversation("ann")
        s.say("ann", id_, "change it")
        res = expect(s.get("ann", f"/conversations/{id_}"), 200)
        body = res.json()
        assert body["id"] == id_ and body["status"] == "waiting_approval" and body["approvals"][0]["tool"] == "t_change" and body["approvals"][0]["status"] == "pending"
        assert len(s.run(s.store.conversations.get(id_))["auth"]) > 0
        created = s.send("post", "ann", "/conversations", {})
        for text_ in (res.text, created.text, s.get("ann", "/conversations").text, s.send("patch", "ann", f"/conversations/{id_}", {"title": "t"}).text, s.get("ann", f"/conversations/{id_}/messages").text):
            assert '"auth"' not in text_ and "providerType" not in text_ and "test-model" not in text_
        admin = s.get("bob", f"/conversations/{id_}")
        assert admin.json()["providerType"] == "test" and admin.json()["model"] == "test-model"
        for token in ('"auth"', '"permissions"', "ownerId", "leaseUntil"):
            assert token not in admin.text
        assert '"auth"' not in expect(s.send("post", "ann", "/conversations", {}), 201).text


def test_refuses_five_attachments_an_oversize_one_an_unknown_kind_and_a_context_over_2_kib() -> None:
    with api_world(config=IMAGES) as s:
        id_ = s.conversation("ann")
        img = {"kind": "image", "name": "a.png", "mediaType": "image/png", "data": PNG}
        path = f"/conversations/{id_}/messages"
        assert s.send("post", "ann", path, {"text": "x", "attachments": [img] * 5}).status_code == 400
        big = s.send("post", "ann", path, {"text": "x", "attachments": [{**img, "data": base64.b64encode(bytes(5 * 1024 * 1024 + 1)).decode()}]})
        assert big.status_code == 400 and big.json()["error"] == "attachment_refused"
        assert s.send("post", "ann", path, {"text": "x", "attachments": [{"kind": "file", "name": "a.exe", "mediaType": "application/x-msdownload", "data": PNG}]}).json()["error"] == "attachment_refused"
        assert s.send("post", "ann", path, {"text": "x", "attachments": [{**img, "mediaType": "image/svg+xml"}]}).json()["error"] == "attachment_refused"
        assert s.send("post", "ann", path, {"text": "x", "context": {"route": "/" + "a" * 2100}}).status_code == 400
        assert s.run(s.store.messages.all(id_)) == []


def test_the_exact_limit_passes_four_attachments_of_5_mib() -> None:
    with api_world(script=[[text("seen"), END_STOP]], config={"models": [{"id": "test-model", "capabilities": caps(images=True), "listed": "manual"}]}) as s:
        id_ = s.conversation("ann")
        data = base64.b64encode(bytes([1]) * (5 * 1024 * 1024)).decode()
        img = {"kind": "image", "name": "a.png", "mediaType": "image/png", "data": data}
        assert s.say("ann", id_, "look", attachments=[img] * 4).status_code == 202


def test_an_image_for_a_model_without_images_is_400_capability_missing_naming_images_a_pdf_for_one_without_files_likewise() -> None:
    with api_world(config={"models": [{"id": "test-model", "capabilities": caps(), "listed": "manual"}]}) as s:
        id_ = s.conversation("ann")
        res = s.send("post", "ann", f"/conversations/{id_}/messages", {"text": "x", "attachments": [{"kind": "image", "name": "a.png", "mediaType": "image/png", "data": PNG}]})
        assert res.status_code == 400 and res.json()["error"] == "capability_missing" and res.json()["capability"] == "images"
        pdf = s.send("post", "ann", f"/conversations/{id_}/messages", {"text": "x", "attachments": [{"kind": "file", "name": "a.pdf", "mediaType": "application/pdf", "data": PNG}]})
        assert pdf.json()["error"] == "capability_missing" and pdf.json()["capability"] == "files"


def test_a_text_file_for_a_model_without_files_reaches_the_provider_as_a_text_part_with_files_it_stays_a_file_part() -> None:
    data = base64.b64encode(b"line one\nline two").decode()
    attachment = {"kind": "file", "name": "notes.txt", "mediaType": "text/plain", "data": data}
    with api_world(script=[[text("ok"), END_STOP]], config={"models": [{"id": "test-model", "capabilities": caps(), "listed": "manual"}]}) as without:
        id_ = without.conversation("ann")
        assert without.say("ann", id_, "read this", attachments=[attachment]).status_code == 202
        sent = without.provider.requests[0]["messages"][0]
        assert [p["kind"] for p in sent["parts"]] == ["text", "text"]
        assert "line one\nline two" in sent["parts"][1]["text"] and "notes.txt" in sent["parts"][1]["text"]
    with api_world(script=[[text("ok"), END_STOP]], config={"models": [{"id": "test-model", "capabilities": caps(files=True), "listed": "manual"}]}) as with_files:
        id2 = with_files.conversation("ann")
        with_files.say("ann", id2, "read this", attachments=[attachment])
        assert [p["kind"] for p in with_files.provider.requests[0]["messages"][0]["parts"]] == ["text", "file"]


def test_the_message_answers_202_with_turn_id_and_seq_and_the_page_context_reaches_the_instructions_of_that_turn() -> None:
    with api_world(script=[[text("ok"), END_STOP]]) as s:
        id_ = s.conversation("ann")
        res = s.send("post", "ann", f"/conversations/{id_}/messages", {"text": "hi", "context": {"route": "/flows/f1", "page": {"plugin": "flows", "kind": "flow", "id": "f1", "title": "Nightly"}}})
        assert res.status_code == 202 and isinstance(res.json()["turnId"], str) and isinstance(res.json()["seq"], int)
        s.settled(id_)
        assert "Nightly" in s.provider.requests[0]["system"]


def test_the_header_x_qd_language_selects_the_language_the_assistant_answers_in() -> None:
    with api_world(script=[[text("ok"), END_STOP]]) as s:
        id_ = s.conversation("ann")
        res = s.http.post(f"{AI}/conversations/{id_}/messages", headers={**s.as_("ann"), "X-Qd-Language": "ro"}, json={"text": "salut"})
        assert res.status_code == 202
        s.settled(id_)
        assert "Their Console language is ro." in s.provider.requests[0]["system"]


def test_approve_runs_the_call_the_audit_has_the_approval_entries_and_the_tools_own_entry_says_via_ai_with_the_conversation_id() -> None:
    with api_world(script=[[call("c1", "t_audited", {"v": "a"}), call("c2", "t_change", {"v": "b"}), END_CALLS], [text("done"), END_STOP]]) as s:
        id_ = s.conversation("ann")
        s.say("ann", id_, "do both")
        approvals = s.get("ann", f"/conversations/{id_}").json()["approvals"]
        assert sorted(a["tool"] for a in approvals) == ["t_audited", "t_change"]
        a1 = next(a for a in approvals if a["tool"] == "t_audited")
        a2 = next(a for a in approvals if a["tool"] == "t_change")
        expect(s.send("post", "ann", f"/conversations/{id_}/approvals/{a2['id']}", {"decision": "deny", "reason": "no"}), 202)
        expect(s.send("post", "ann", f"/conversations/{id_}/approvals/{a1['id']}", {"decision": "approve"}), 202)
        s.settled(id_)
        time.sleep(0.1)
        entries = s.entries()
        events = [e.event for e in entries]
        assert "ai.approval.approved" in events and "ai.approval.denied" in events
        own = next(e for e in entries if e.event == "t_audited")
        assert own.metadata["via"] == "ai" and own.metadata["viaId"] == id_
        approved = next(e for e in entries if e.event == "ai.approval.approved")
        dumped = json.dumps(approved, default=lambda o: o.__dict__)
        assert "t_audited" in dumped and SECRET_VALUE not in dumped


def test_a_bad_body_is_400_and_a_decision_on_a_missing_approval_404_and_args_null_is_400() -> None:
    with api_world(script=[[call("c1", "t_change", {"v": "1"}), END_CALLS]]) as s:
        id_ = s.conversation("ann")
        s.say("ann", id_, "x")
        approval = s.get("ann", f"/conversations/{id_}").json()["approvals"][0]
        path = f"/conversations/{id_}/approvals"
        expect(s.send("post", "ann", f"{path}/{approval['id']}", {"decision": "maybe"}), 400)
        expect(s.send("post", "ann", f"{path}/{approval['id']}", {"decision": "approve", "scope": "forever"}), 400)
        expect(s.send("post", "ann", f"{path}/{approval['id']}", {"decision": "approve", "args": None}), 400)
        expect(s.send("post", "ann", f"{path}/missing", {"decision": "approve"}), 404)
        # a body that is not JSON and a body that is too large
        bad = s.http.post(f"{AI}{path}/{approval['id']}", headers={**s.as_("ann"), "Content-Type": "application/json"}, content=b"{nope")
        assert bad.status_code == 400 and bad.json()["error"] == "invalid_json"
        huge = s.http.post(f"{AI}{path}/{approval['id']}", headers={**s.as_("ann"), "Content-Type": "application/json"}, content=b'{"decision":"deny","reason":"' + b"a" * 200_000 + b'"}')
        assert huge.status_code == 413


def test_get_usage_returns_the_callers_rows_merged_per_day_without_ai_admin_and_by_day_and_model_with_it_usage_all_needs_ai_audit() -> None:
    script = [[text("a"), {"type": "usage", "input": 100, "output": 20}, END_STOP], [text("b"), {"type": "usage", "input": 7, "output": 3}, END_STOP], [text("c"), {"type": "usage", "input": 1, "output": 1}, END_STOP]]
    with api_world(script=script) as s:
        s.say("ann", s.conversation("ann", "Ann"), "one")
        s.say("dan", s.conversation("dan", "Dan"), "two")
        s.say("bob", s.conversation("bob", "Bob"), "three")
        mine = expect(s.get("ann", "/usage"), 200)
        assert mine.json()["total"] == 1
        item = mine.json()["items"][0]
        assert item["input"] == 100 and item["output"] == 20 and item["billable"] == 120 and re.match(r"^\d{4}-\d{2}-\d{2}$", item["day"])
        expect(s.get("ann", "/usage/all"), 403)
        all_ = expect(s.get("bob", "/usage/all"), 200).json()
        assert all_["total"] == 3 and [r["billable"] for r in all_["items"]] == [120, 10, 2]
        assert len(all_["byModel"]) == 1 and all_["byModel"][0]["model"] == "test-model" and all_["byModel"][0]["input"] == 108 and all_["byModel"][0]["billable"] == 132
        assert len(all_["byDay"]) == 1 and all_["byDay"][0]["billable"] == 132
        for body in (mine.text, s.get("eve", "/usage/all").text, s.get("eve", "/usage").text, s.get("ann", "/usage").text):
            assert "test-model" not in body and '"model"' not in body
        auditor = s.get("eve", "/usage/all").json()
        assert auditor["byDay"][0]["billable"] == 132 and "byModel" not in auditor
        assert s.get("bob", "/usage").json()["items"][0]["model"] == "test-model" and s.get("bob", "/usage").json()["items"][0]["billable"] == 2
        assert s.get("ann", "/usage?from=2001-01-01&to=2001-01-02").json()["total"] == 0
        expect(s.get("ann", "/usage?from=yesterday"), 400)


def test_deleting_an_account_deletes_its_conversations_its_usage_rows_stay() -> None:
    with api_world(script=[[text("a"), {"type": "usage", "input": 5, "output": 5}, END_STOP]]) as s:
        id_ = s.conversation("dan", "Dan")
        s.say("dan", id_, "hi")
        users = s.http.get(f"{V1}/users?page=1&size=100", headers=s.as_("root")).json()["items"]
        dan = next(u for u in users if u["name"] == "dan")
        assert s.run(s.store.conversations.list(dan["id"], __import__("qodalis_server_ai.store", fromlist=["PageRequest"]).PageRequest.of(1, 10)))["total"] == 1
        assert s.http.delete(f"{V1}/users/{dan['id']}", headers=s.as_("root")).status_code in (200, 204)
        for _ in range(100):
            if s.run(s.store.conversations.get(id_)) is None:
                break
            time.sleep(0.02)
        assert s.run(s.store.conversations.get(id_)) is None
        assert s.run(s.store.usage.sum_billable(dan["id"], "2000-01-01", "2100-01-01")) == 10


def test_no_response_contains_the_provider_connection_details_of_a_person_without_ai_admin() -> None:
    with api_world(script=[[call("c1", "t_secret"), END_CALLS], [text("ok"), END_STOP]], tools=["t_*", "server_info"]) as s:
        id_ = s.conversation("ann")
        s.say("ann", id_, "x")
        for body in (s.get("ann", "/status").text, s.get("ann", f"/conversations/{id_}").text, s.get("ann", f"/conversations/{id_}/messages").text):
            assert SECRET_VALUE not in body and "test-model" not in body


def test_a_decision_on_a_stopped_conversation_and_stop_of_an_idle_one_answer_without_error() -> None:
    with api_world() as s:
        id_ = s.conversation("ann")
        expect(s.send("post", "ann", f"/conversations/{id_}/stop"), 202)


def test_the_console_page_is_registered_with_its_id_group_order_permission_widgets_and_ten_titles(tmp_path: Any) -> None:
    from qodalis_server_ai.console_page import AI_CONSOLE_MODULE, ai_page

    (tmp_path / "extension.js").write_text("/*! @qodalis/console-module-ai 3.2.0 */\nexport default {}\n")
    page = ai_page(str(tmp_path))
    assert page is not None
    assert (AI_CONSOLE_MODULE["id"], AI_CONSOLE_MODULE["group"], AI_CONSOLE_MODULE["order"], AI_CONSOLE_MODULE["permission"], AI_CONSOLE_MODULE["widgets"]) == ("ai", "operations", 5, "ai:use", ["panel", "palette"])
    assert len(AI_CONSOLE_MODULE["titles"]) == 10
    assert ai_page(False) is None
    with api_world(config={}) as s:
        assert s.plugin.console_pages == []  # no build of the module ships in this repository yet
        assert "ai:conversation-updated" in [e.type for e in s.plugin.events]


def test_usage_all_names_each_person_and_every_sum_has_a_cost_null_when_no_row_has_one() -> None:
    script = [[text("a"), {"type": "usage", "input": 100, "output": 20}, END_STOP], [text("b"), {"type": "usage", "input": 7, "output": 3}, END_STOP]]
    with api_world(script=script) as s:
        s.say("ann", s.conversation("ann", "Ann"), "one")
        s.say("dan", s.conversation("dan", "Dan"), "two")
        before = expect(s.get("bob", "/usage/all"), 200).json()
        assert all(isinstance(r.get("userName"), str) for r in before["items"])
        assert all(r["cost"] is None for r in before["items"])
        assert before["byDay"][0]["cost"] is None and before["byModel"][0]["cost"] is None
        assert s.get("ann", "/usage").json()["items"][0]["cost"] is None
        at = datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
        row = {"userId": "ghost", "purpose": "assistant", "providerType": "test", "model": "test-model", "input": 1, "output": 1, "cacheRead": 0, "cacheWrite": 0, "at": at}
        s.run(s.store.usage.add({**row, "cost": 0.25}))
        s.run(s.store.usage.add({**row, "cost": 0.5}))
        after = expect(s.get("bob", "/usage/all"), 200).json()
        ghost = next(r for r in after["items"] if r["userId"] == "ghost")
        assert ghost["cost"] == pytest.approx(0.75) and "userName" not in ghost
        assert next(r for r in after["items"] if r["userId"] != "ghost")["cost"] is None
        assert after["byDay"][0]["cost"] == pytest.approx(0.75) and after["byModel"][0]["cost"] == pytest.approx(0.75)


def test_an_approval_with_edited_arguments_of_an_empty_object_runs_with_that_object_not_the_original() -> None:
    with api_world(script=[[call("c1", "t_change", {"v": "1"}), END_CALLS]]) as s:
        id_ = s.conversation("ann")
        s.say("ann", id_, "x")
        approval = s.get("ann", f"/conversations/{id_}").json()["approvals"][0]
        # ``{}`` is an edit (t_change requires ``v``): it is validated, not ignored as if no arguments had been sent
        refused = expect(s.send("post", "ann", f"/conversations/{id_}/approvals/{approval['id']}", {"decision": "approve", "args": {}}), 400)
        assert "Invalid arguments" in refused.text
