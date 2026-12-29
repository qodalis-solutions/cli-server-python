"""Custom actions (contract section 7a): a stored definition becomes the step ``custom.<name>``; end to end through the engine."""

from __future__ import annotations

import json
from typing import Any

import pytest

from qodalis_server_flows import SYSTEM_CALLER, QdFlowsBuilder
from qodalis_server_flows.errors import FlowsError
from qodalis_server_flows.actions.model import validate_action

from .flows_actions_helpers import F, SECRET, actions_rig, flow_with

GREET = {"name": "greet", "title": "Greet", "permissions": ["commands:execute"], "inputs": [{"name": "name", "type": "string", "required": True, "default": "world"}], "run": {"type": "command", "commands": ["echo Hello, {{ input.name }}"]}}


def ticket(url: str) -> dict[str, Any]:
    return {"name": "create_ticket", "title": "Create a ticket", "permissions": ["http:request"], "group": "Help desk",
            "inputs": [{"name": "subject", "title": "Subject", "type": "string", "required": True}, {"name": "priority", "type": "select", "options": ["low", "normal", "high"], "default": "normal"}],
            "run": {"type": "http", "method": "POST", "url": f"{url}/api/tickets", "headers": {"Authorization": "Bearer {{ secrets.desk }}"}, "body": {"subject": "{{ input.subject }}", "priority": "{{ input.priority }}"}},
            "output": "result.body.id"}


def err(r: Any, fn: Any, *args: Any) -> FlowsError:
    with pytest.raises(FlowsError) as info:
        r.call(fn(*args))
    return info.value


def test_creating_one_adds_it_to_steps_and_schema_with_a_new_etag_and_deleting_removes_it() -> None:
    with actions_rig() as r:
        steps0 = r.client.get(f"{F}/steps")
        schema0 = r.client.get(f"{F}/schema")
        r.make(ticket(r.base_url))
        steps = r.client.get(f"{F}/steps")
        assert steps.headers["etag"] != steps0.headers["etag"]
        entry = next(s for s in steps.json() if s["type"] == "custom.create_ticket")
        assert entry["title"] == "Create a ticket" and entry["group"] == "Help desk" and entry["available"] is True and entry["ports"] == ["out"]
        assert entry["requiredPermissions"] == ["http:request"] and entry["plugin"] == "custom"
        assert entry["configSchema"]["required"] == ["subject"]
        assert entry["configSchema"]["properties"]["subject"] == {"type": "string", "title": "Subject"} or entry["configSchema"]["properties"]["subject"]["title"] == "Subject"
        assert entry["configSchema"]["properties"]["priority"]["enum"] == ["low", "normal", "high"]
        schema = r.client.get(f"{F}/schema")
        assert schema.headers["etag"] != schema0.headers["etag"] and "custom.create_ticket" in json.dumps(schema.json())
        r.call(r.flows.actions.remove(SYSTEM_CALLER, "create_ticket"))
        assert not any(s["type"] == "custom.create_ticket" for s in r.client.get(f"{F}/steps").json())


def test_defaults_group_custom_an_icon_and_the_name_as_title() -> None:
    with actions_rig() as r:
        r.make({"name": "plain", "permissions": ["commands:execute"], "run": {"type": "command", "commands": ["echo x"]}})
        entry = next(s for s in r.flows.registry.catalog() if s["type"] == "custom.plain")
        assert entry["title"] == "plain" and entry["group"] == "Custom" and entry["available"] is True and entry["icon"]


def test_a_command_action_runs_through_the_real_executor_as_the_flow() -> None:
    with actions_rig() as r:
        r.make(GREET)
        r.publish("say-hi", flow_with("custom.greet", {"name": "Ana"}, ["commands:execute"]))
        done = r.run("say-hi")
        assert done["status"] == "completed", done
        assert r.ran == ["echo Hello, Ana"]
        out = done["output"]["out"]
        assert out["exitCode"] == 0 and isinstance(out["outputs"], list) and out["text"] == "Hello, Ana"


def test_a_failing_command_is_command_failed_and_a_command_the_flow_may_not_run_is_permission_denied() -> None:
    with actions_rig() as r:
        r.make({"name": "broken", "permissions": ["commands:execute"], "run": {"type": "command", "commands": ["boom"]}})
        r.publish("fails", flow_with("custom.broken", {}, ["commands:execute"]))
        failed = r.run("fails")
        assert failed["status"] == "failed" and failed["error"]["code"] == "command_failed" and failed["error"]["nodeId"] == "act"
        r.make(GREET)
        r.publish("no-perm2", flow_with("custom.greet", {"name": "x"}))
        denied = r.run("no-perm2")
        assert denied["status"] == "failed" and denied["error"]["code"] == "permission_denied"


def test_an_http_action_renders_sends_the_secret_answers_by_the_output_expression_and_the_secret_never_reaches_the_stored_run() -> None:
    with actions_rig() as r:
        r.make(ticket(r.base_url))
        r.publish("open-ticket", flow_with("custom.create_ticket", {"subject": "Printer on fire"}, ["http:request"]))
        done = r.run("open-ticket")
        assert done["status"] == "completed", done
        assert done["output"] == {"out": "T-1"}
        assert len(r.requests) == 1
        req = r.requests[0]
        assert req["method"] == "POST" and req["url"] == "/api/tickets" and req["headers"]["authorization"] == f"Bearer {SECRET}"
        assert json.loads(req["body"]) == {"subject": "Printer on fire", "priority": "normal"}
        stored = json.dumps([r.call(r.flows.store.get_run(done["id"])), r.call(r.flows.store.list_steps(done["id"], __import__("qodalis_server_flows.store", fromlist=["PageRequest"]).PageRequest.of(1, 50)))["items"]])
        assert SECRET not in stored


def test_the_output_can_be_a_template_object_and_the_default_output_is_the_whole_result() -> None:
    with actions_rig() as r:
        r.make({**ticket(r.base_url), "name": "ticket_obj", "output": {"ticket": "{{ result.body.id }}", "status": "{{ result.status }}", "subject": "{{ input.subject }}"}})
        without = {**ticket(r.base_url), "name": "ticket_all"}
        del without["output"]
        r.make(without)
        r.publish("obj", flow_with("custom.ticket_obj", {"subject": "S"}, ["http:request"]))
        r.publish("all", flow_with("custom.ticket_all", {"subject": "S"}, ["http:request"]))
        assert r.run("obj")["output"] == {"out": {"ticket": "T-1", "status": 200, "subject": "S"}}
        full = r.run("all")["output"]["out"]
        assert full["status"] == 200 and full["body"] == {"id": "T-1"}


def test_an_http_action_needs_http_request_also_at_publish() -> None:
    with actions_rig() as r:
        r.make(ticket(r.base_url))
        flow = r.call(r.flows.service.create(SYSTEM_CALLER, {"name": "no-http", "definition": flow_with("custom.create_ticket", {"subject": "S"})}))
        e = err(r, r.flows.service.publish, SYSTEM_CALLER, flow["id"], {})
        assert e.code == "invalid_definition" and "permission" in e.details["issues"][0]["code"]


def test_an_http_status_failure_takes_the_error_branch_and_its_answer_is_readable_there() -> None:
    with actions_rig() as r:
        r.answer.update(status=503, body={"message": "desk is down"})
        r.make(ticket(r.base_url))
        r.publish("branch", flow_with("custom.create_ticket", {"subject": "S"}, ["http:request"], on_error=True))
        done = r.run("branch")
        assert done["status"] == "completed" and done["output"] == {"error": "http_status", "body": {"message": "desk is down"}}


def test_a_flow_action_starts_the_flow_waits_or_answers_at_once_and_a_failing_inner_flow_fails_the_step() -> None:
    with actions_rig() as r:
        r.publish("inner", {"schema": 1, "nodes": [MANUAL(), {"id": "done", "type": "control.end", "config": {"output": {"echo": "{{ trigger.input.word }}"}}}], "edges": [{"id": "e1", "from": "trigger", "to": "done", "port": "out"}]})
        r.make({"name": "call_inner", "permissions": ["flows:run"], "inputs": [{"name": "word", "type": "string"}], "run": {"type": "flow", "flow": "inner", "input": {"word": "{{ input.word }}"}}})
        r.make({"name": "fire_inner", "permissions": ["flows:run"], "inputs": [{"name": "word", "type": "string"}], "run": {"type": "flow", "flow": "inner", "input": {"word": "{{ input.word }}"}, "wait": False}})
        r.publish("outer-wait", flow_with("custom.call_inner", {"word": "hi"}, ["flows:run"]))
        r.publish("outer-fire", flow_with("custom.fire_inner", {"word": "hi"}, ["flows:run"]))
        waited = r.run("outer-wait")
        assert waited["status"] == "completed" and waited["output"]["out"]["status"] == "completed" and waited["output"]["out"]["output"] == {"echo": "hi"}
        assert r.run("outer-fire")["output"]["out"]["status"] == "started"
        r.publish("inner-bad", {"schema": 1, "nodes": [MANUAL(), {"id": "x", "type": "control.fail", "config": {"message": "nope"}}], "edges": [{"id": "e1", "from": "trigger", "to": "x", "port": "out"}]})
        r.make({"name": "call_bad", "permissions": ["flows:run"], "run": {"type": "flow", "flow": "inner-bad"}})
        r.publish("outer-bad", flow_with("custom.call_bad", {}, ["flows:run"]))
        failed = r.run("outer-bad")
        assert failed["status"] == "failed" and failed["error"]["code"] == "step_error" and "the flow inner-bad failed: nope" in failed["error"]["message"]


def MANUAL() -> dict[str, Any]:
    return {"id": "trigger", "type": "trigger.manual", "config": {}}


def test_required_inputs_are_enforced_at_publish_and_at_run_and_defaults_fill_the_rest() -> None:
    with actions_rig() as r:
        r.make(ticket(r.base_url))
        flow = r.call(r.flows.service.create(SYSTEM_CALLER, {"name": "missing", "definition": flow_with("custom.create_ticket", {}, ["http:request"])}))
        e = err(r, r.flows.service.publish, SYSTEM_CALLER, flow["id"], {})
        assert e.code == "invalid_definition"
        assert any(i["code"] == "missing_field" and i["nodeId"] == "act" and i["field"] == "subject" for i in e.details["issues"])
        bad = r.call(r.flows.service.create(SYSTEM_CALLER, {"name": "bad-select", "definition": flow_with("custom.create_ticket", {"subject": "S", "priority": "urgent"}, ["http:request"])}))
        assert err(r, r.flows.service.publish, SYSTEM_CALLER, bad["id"], {}).code == "invalid_definition"
        r.publish("templated", flow_with("custom.create_ticket", {"subject": "{{ trigger.input.subject }}"}, ["http:request"]))
        empty = r.run("templated", {})
        assert empty["status"] == "failed" and empty["error"]["code"] == "config_error"
        filled = r.run("templated", {"subject": "From input"})
        assert filled["status"] == "completed"
        assert json.loads(r.requests[-1]["body"]) == {"subject": "From input", "priority": "normal"}


def test_number_boolean_json_and_text_inputs_keep_their_types_in_the_templates() -> None:
    with actions_rig() as r:
        r.make({"name": "typed", "permissions": ["http:request"], "inputs": [{"name": "count", "type": "number", "default": 3}, {"name": "flag", "type": "boolean", "default": False}, {"name": "data", "type": "json"}, {"name": "note", "type": "text"}],
                "run": {"type": "http", "method": "POST", "url": f"{r.base_url}/typed", "body": {"count": "{{ input.count }}", "flag": "{{ input.flag }}", "data": "{{ input.data }}", "note": "{{ input.note }}"}}})
        r.publish("typed-flow", flow_with("custom.typed", {"flag": True, "data": {"a": [1, 2]}, "note": "line1\nline2"}, ["http:request"]))
        assert r.run("typed-flow")["status"] == "completed"
        assert json.loads(r.requests[0]["body"]) == {"count": 3, "flag": True, "data": {"a": [1, 2]}, "note": "line1\nline2"}


def test_an_update_changes_the_next_run_without_republishing() -> None:
    with actions_rig() as r:
        created = r.make(GREET)
        r.publish("greeter", flow_with("custom.greet", {"name": "Ana"}, ["commands:execute"]))
        assert r.run("greeter")["output"]["out"]["text"] == "Hello, Ana"
        updated = r.call(r.flows.actions.update(SYSTEM_CALLER, "greet", {"definition": {**GREET, "run": {"type": "command", "commands": ["echo Goodbye, {{ input.name }}"]}}, "expectedRevision": created["revision"]}))
        assert updated["revision"] == 2
        assert r.run("greeter")["output"]["out"]["text"] == "Goodbye, Ana"


def test_a_stale_revision_answers_conflict_with_the_current_one_and_changes_nothing() -> None:
    with actions_rig() as r:
        r.make(GREET)
        r.call(r.flows.actions.update(SYSTEM_CALLER, "greet", {"definition": {**GREET, "title": "Two"}, "expectedRevision": 1}))
        e = err(r, r.flows.actions.update, SYSTEM_CALLER, "greet", {"definition": {**GREET, "title": "Three"}, "expectedRevision": 1})
        assert (e.status, e.code, e.details) == (409, "conflict", {"revision": 2})
        assert r.call(r.flows.actions.get(SYSTEM_CALLER, "greet"))["title"] == "Two"
        e = err(r, r.flows.actions.update, SYSTEM_CALLER, "greet", {"definition": {**GREET, "name": "renamed"}, "expectedRevision": 2})
        assert e.code == "invalid_field" and e.field == "name"


def test_deleting_an_action_a_flow_uses_is_in_use_force_deletes_publish_answers_unknown_type_and_a_run_fails_step_unavailable() -> None:
    with actions_rig() as r:
        r.make(GREET)
        r.publish("uses-greet", flow_with("custom.greet", {"name": "x"}, ["commands:execute"]))
        draft_only = r.call(r.flows.service.create(SYSTEM_CALLER, {"name": "draft-uses", "definition": flow_with("custom.greet", {"name": "y"}, ["commands:execute"])}))
        e = err(r, r.flows.actions.remove, SYSTEM_CALLER, "greet")
        assert (e.status, e.code, e.details) == (409, "in_use", {"flows": ["draft-uses", "uses-greet"]})
        r.call(r.flows.actions.remove(SYSTEM_CALLER, "greet", True))
        e = err(r, r.flows.service.publish, SYSTEM_CALLER, draft_only["id"], {})
        assert e.code == "invalid_definition" and any(i["code"] == "unknown_type" for i in e.details["issues"])
        failed = r.run("uses-greet")
        assert failed["status"] == "failed" and failed["error"]["code"] == "step_unavailable" and failed["error"]["nodeId"] == "act"
        r.make({"name": "unused", "permissions": ["commands:execute"], "run": {"type": "command", "commands": ["echo x"]}})
        r.call(r.flows.actions.remove(SYSTEM_CALLER, "unused"))
        assert err(r, r.flows.actions.get, SYSTEM_CALLER, "unused").status == 404


def test_code_actions_are_listed_usable_read_only_and_a_name_stored_actions_cannot_take() -> None:
    with actions_rig(lambda b: b.add_action(GREET)) as r:
        view = r.call(r.flows.actions.get(SYSTEM_CALLER, "greet"))
        assert view["id"] == "code:greet" and view["origin"] == "code" and view["type"] == "custom.greet" and view["revision"] == 1
        assert [(a["name"], a["origin"]) for a in r.call(r.flows.actions.list(SYSTEM_CALLER, {}))["items"]] == [("greet", "code")]
        assert err(r, r.flows.actions.update, SYSTEM_CALLER, "greet", {"definition": GREET, "expectedRevision": 1}).code == "code_action"
        assert err(r, r.flows.actions.remove, SYSTEM_CALLER, "greet").code == "code_action"
        e = err(r, r.flows.actions.create, SYSTEM_CALLER, {"definition": GREET})
        assert (e.status, e.code) == (409, "name_taken")
        r.publish("code-greet", flow_with("custom.greet", {"name": "Code"}, ["commands:execute"]))
        assert r.run("code-greet")["output"]["out"]["text"] == "Hello, Code"


def test_a_wrong_code_action_fails_the_build_with_its_first_problem() -> None:
    with pytest.raises(ValueError, match=r"the action Bad Name is not valid: name:"):
        QdFlowsBuilder().use_memory().add_action({"name": "Bad Name", "run": {"type": "command", "commands": ["echo"]}}).build()


OK = {"name": "a", "run": {"type": "command", "commands": ["echo"]}}


def codes(definition: Any) -> list[tuple[str, str]]:
    return [(i["code"], i["field"]) for i in validate_action(definition)]


def fields(definition: Any) -> list[str]:
    return [i["field"] for i in validate_action(definition)]


def test_validation_names_inputs_and_the_kind_fields() -> None:
    assert validate_action(OK) == []
    assert codes({**OK, "name": "Has-Dash"}) == [("invalid_field", "name")]
    assert fields({**OK, "inputs": [{"name": "a", "type": "string"}, {"name": "a", "type": "number"}]}) == ["inputs.1.name"]
    assert fields({**OK, "inputs": [{"name": "Bad", "type": "string"}]})[0] == "inputs.0.name"
    assert fields({**OK, "inputs": [{"name": "x", "type": "colour"}]})[0] == "inputs.0.type"
    assert codes({**OK, "inputs": [{"name": "x", "type": "select"}]})[0] == ("missing_field", "inputs.0.options")
    assert fields({**OK, "inputs": [{"name": "x", "type": "select", "options": ["a"], "default": "b"}]})[0] == "inputs.0.default"
    assert fields({**OK, "inputs": [{"name": "x", "type": "number", "default": "one"}]})[0] == "inputs.0.default"
    assert fields({**OK, "inputs": [{"name": f"i{n}", "type": "string"} for n in range(31)]})[0] == "inputs"
    assert codes({"name": "a"})[0] == ("missing_field", "run")
    assert fields({"name": "a", "run": {"type": "command", "commands": []}})[0] == "run.commands"
    assert fields({"name": "a", "run": {"type": "http"}})[0] == "run.url"
    assert fields({"name": "a", "run": {"type": "http", "url": "https://x.test", "method": "FETCH"}})[0] == "run.method"
    assert fields({"name": "a", "run": {"type": "flow"}})[0] == "run.flow"
    assert fields({"name": "a", "run": {"type": "ssh"}})[0] == "run.type"


def test_validation_templates_and_the_output_are_parsed_and_unknown_roots_are_issues() -> None:
    assert validate_action({**OK, "run": {"type": "command", "commands": ["echo {{ input.name }} {{ secrets.k }} {{ run.id }} {{ flow.name }}"]}}) == []
    assert codes({**OK, "run": {"type": "command", "commands": ["echo {{ "]}})[0] == ("invalid_expression", "run.commands.0")
    found = validate_action({**OK, "run": {"type": "command", "commands": ["echo {{ vars.x }}"]}})[0]
    assert (found["code"], found["field"]) == ("invalid_expression", "run.commands.0") and "vars is not available" in found["message"]
    assert codes({**OK, "run": {"type": "command", "commands": ["echo {{ trigger.input }}"]}})[0][0] == "invalid_expression"
    assert validate_action({**OK, "output": "result.text"}) == []
    assert codes({**OK, "output": "result.x +"})[0] == ("invalid_expression", "output")
    found = validate_action({**OK, "output": "secrets.k"})[0]
    assert found["field"] == "output" and "secrets is not available" in found["message"]
    assert validate_action({**OK, "output": {"a": "{{ input.x }} {{ result.y }}"}}) == []
    assert fields({**OK, "output": {"a": "{{ run.id }}"}})[0] == "output.a"


def test_the_flows_yaml_reads_a_custom_action_step() -> None:
    with actions_rig() as r:
        r.make(GREET)
        yaml_text = "name: yaml-greet\npermissions: [commands:execute]\ntrigger:\n  type: manual\nsteps:\n  - id: hi\n    type: custom.greet\n    with:\n      name: Ana\n"
        checked = r.call(r.flows.service.yaml_check(SYSTEM_CALLER, {"yaml": yaml_text}))
        assert checked["errors"] == []
        imported = r.call(r.flows.service.import_yaml(SYSTEM_CALLER, {"yaml": yaml_text}))
        assert imported["flows"][0]["name"] == "yaml-greet"
        exported = r.call(r.flows.service.to_yaml(SYSTEM_CALLER, {"ids": ["yaml-greet"]}))
        assert "type: custom.greet" in exported["yaml"]
        assert r.call(r.flows.service.yaml_check(SYSTEM_CALLER, {"yaml": exported["yaml"]}))["errors"] == []
        wrong = r.call(r.flows.service.yaml_check(SYSTEM_CALLER, {"yaml": yaml_text.replace("name: Ana", "nam: Ana")}))
        assert [(e["code"], e["line"], e["column"]) for e in wrong["errors"]] == [("invalid_field", 9, 7)]


def test_the_actions_api_creates_lists_updates_tests_and_deletes() -> None:
    with actions_rig() as r:
        created = r.client.post(f"{F}/actions", json={"definition": GREET})
        assert created.status_code == 201 and created.json()["name"] == "greet"
        assert r.client.post(f"{F}/actions", json={"definition": GREET}).status_code == 409
        assert [a["name"] for a in r.client.get(f"{F}/actions").json()["items"]] == ["greet"]
        assert r.client.get(f"{F}/actions/greet").json()["revision"] == 1
        assert r.client.post(f"{F}/actions/validate", json={"definition": {"name": "Bad"}}).json()["issues"][0]["field"] == "name"
        updated = r.client.put(f"{F}/actions/greet", json={"definition": {**GREET, "title": "Hi"}, "expectedRevision": 1})
        assert updated.status_code == 200 and updated.json()["revision"] == 2
        tested = r.client.post(f"{F}/actions/greet/test", json={"input": {"name": "Zed"}}).json()
        assert tested["status"] == "completed" and tested["output"]["text"] == "Hello, Zed" and isinstance(tested["durationMs"], int)
        assert r.client.delete(f"{F}/actions/greet").status_code == 204
        assert r.client.get(f"{F}/actions/greet").status_code == 404


def test_several_instances_the_refresh_finds_another_instances_change() -> None:
    import asyncio

    from qodalis_server_flows.memory_store import MemoryFlowsStore

    async def go() -> None:
        store = MemoryFlowsStore()

        def build() -> Any:
            builder = QdFlowsBuilder().set_console_dir(False).set_action_refresh(0).background(False)
            builder._store = store
            return builder.build()

        a, b = build(), build()
        await a.start()
        await b.start()
        assert b.registry.get("custom.greet") is None
        await a.actions.create(SYSTEM_CALLER, {"definition": GREET})
        assert await b.actions.refresh() is True and b.registry.get("custom.greet") is not None
        assert await b.actions.refresh() is False
        await asyncio.sleep(0.01)
        await a.actions.update(SYSTEM_CALLER, "greet", {"definition": {**GREET, "title": "Greeter"}, "expectedRevision": 1})
        assert await b.actions.refresh() is True and b.registry.get("custom.greet").title == "Greeter"
        await a.actions.remove(SYSTEM_CALLER, "greet")
        assert await b.actions.refresh() is True and b.registry.get("custom.greet") is None
        await a.dispose()
        await b.dispose()

    asyncio.run(go())


def test_a_timestamp_is_built_from_one_clock_read() -> None:
    from datetime import datetime, timezone

    from qodalis_server_flows.actions.service import FlowActionsService

    reads = iter([datetime(2026, 12, 25, 10, 0, 0, 999_000, tzinfo=timezone.utc), datetime(2026, 12, 25, 10, 0, 1, 0, tzinfo=timezone.utc)])
    service = object.__new__(FlowActionsService)
    service.clock = lambda: next(reads)
    assert service._now() == "2026-12-25T10:00:00.999Z"


def test_inside_an_action_a_permission_is_held_only_when_the_flow_and_the_action_both_list_it() -> None:
    with actions_rig() as r:
        r.make({"name": "noperm", "run": {"type": "command", "commands": ["echo x"]}})
        r.publish("f-noperm", flow_with("custom.noperm", {}, ["commands:execute"]))
        assert r.run("f-noperm")["error"]["code"] == "permission_denied"
        # the action holds it, the flow does not
        r.make({"name": "hasperm", "permissions": ["commands:execute"], "run": {"type": "command", "commands": ["echo x"]}})
        r.publish("f-hasperm", flow_with("custom.hasperm", {}))
        assert r.run("f-hasperm")["error"]["code"] == "permission_denied"
        # an http action without http:request in its list is refused even when the flow grants it
        r.make({**ticket(r.base_url), "name": "nohttp", "permissions": []})
        r.publish("f-nohttp", flow_with("custom.nohttp", {"subject": "s"}, ["http:request"]))
        assert r.run("f-nohttp")["error"]["code"] == "permission_denied"
        assert len(r.requests) == 0
        # both hold it
        r.publish("f-both", flow_with("custom.hasperm", {}, ["commands:execute"]))
        assert r.run("f-both")["status"] == "completed"


def test_a_wildcard_on_one_side_is_cut_by_the_other_side() -> None:
    from qodalis_server_flows.actions.step import effective_permissions

    assert effective_permissions(["*"], ["http:request"]) == ["http:request"]
    assert effective_permissions(["users:*", "http:request"], ["users:read", "flows:run"]) == ["users:read"]
    assert effective_permissions(["commands:execute"], []) == []
    assert effective_permissions(None, ["x:y"]) == []


def test_saving_an_action_needs_every_permission_it_lists_and_get_and_the_step_catalog_return_the_list() -> None:
    from qodalis_server_flows.service import FlowsCaller

    with actions_rig() as r:
        held = ["flows:edit", "flows:read", "http:request"]
        editor = FlowsCaller(can=lambda p: p in held, user_id="e", user_name="eve", permissions=held)
        with pytest.raises(FlowsError) as info:
            r.call(r.flows.actions.create(editor, {"definition": GREET}))
        assert (info.value.status, info.value.code) == (403, "permission_escalation")
        with pytest.raises(FlowsError) as info:
            r.call(r.flows.actions.create(editor, {"definition": {**GREET, "permissions": ["commands:execute", "users:*"]}}))
        assert info.value.code == "permission_escalation"
        made = r.call(r.flows.actions.create(editor, {"definition": {"name": "web", "permissions": ["http:request"], "run": {"type": "http", "url": "https://example.test/x"}}}))
        assert r.call(r.flows.actions.get(editor, "web"))["definition"]["permissions"] == ["http:request"]
        assert next(e for e in r.flows.registry.catalog() if e["type"] == "custom.web")["actionPermissions"] == ["http:request"]
        with pytest.raises(FlowsError) as info:
            r.call(r.flows.actions.update(editor, "web", {"definition": {"name": "web", "permissions": ["http:request", "commands:execute"], "run": {"type": "command", "commands": ["users delete bob"]}}, "expectedRevision": made["revision"]}))
        assert info.value.code == "permission_escalation"
        assert r.call(r.flows.actions.validate(editor, {"definition": {**GREET, "permissions": "x"}}))["issues"][0]["field"] == "permissions"


def test_the_run_of_an_action_reads_secrets_only_as_bare_references() -> None:
    ok = {"name": "web", "permissions": ["http:request"], "run": {"type": "http", "url": "https://example.test/x", "headers": {"A": "{{ secrets.desk }}"}}}
    assert validate_action(ok) == []
    bad = validate_action({**ok, "run": {**ok["run"], "headers": {"A": "{{ upper(secrets.desk) }}"}}})
    assert [(i["code"], i["field"]) for i in bad] == [("secret_expression", "run.headers.A")]
