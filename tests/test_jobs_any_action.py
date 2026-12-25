"""A runtime job can run any action (contract section 17 and 7b): the built-in actions and plugin steps; templates over { params, job, run, event, secrets }."""

from __future__ import annotations

import json
import re
from typing import Any

import pytest

from qodalis_cli_flows import SYSTEM_CALLER
from qodalis_cli_server_abstractions import COMMANDS_EXECUTOR_SERVICE

from .jobs_helpers import V1, Harness, start_jobs, wait_until
from .jobs_helpers import SYSTEM_JOBS_CALLER

OPEN: list[Harness] = []


@pytest.fixture(autouse=True)
async def _cleanup():
    yield
    for h in OPEN:
        await h.dispose()
    OPEN.clear()


async def build(with_flows: bool) -> Harness:
    def flows_configure(fb: Any, harness: Harness) -> None:
        fb.set_secrets({"desk": "desk-token-4711"})
        fb.set_notifications(lambda: harness.cli.notifications)
        fb.set_executor(lambda: harness.cli.builder.plugin_services.get(COMMANDS_EXECUTOR_SERVICE))

    h = await start_jobs(flows=with_flows, flows_configure=flows_configure)
    OPEN.append(h)
    return h


def job(name: str, run: dict, **extra: Any) -> dict[str, Any]:
    return {"name": name, "permissions": ["commands:execute"], "run": run, **extra}


async def finished(h: Harness, name: str) -> Any:
    async def read() -> Any:
        items, _ = await h.runs(name)
        return next((e for e in items if e.status != "running"), None)

    return await wait_until(read)


async def test_which_kinds_a_job_may_have_without_flows_command_http_flow_unavailable():
    without = await build(False)
    assert [[k["type"], k["available"]] for k in without.definitions.kinds()] == [["command", True], ["http", True], ["flow", False]]


async def test_with_flows_also_every_available_action_step_never_a_trigger_a_control_step_action_command_or_action_http():
    from qodalis_cli_server_abstractions import FlowStepType

    h = await build(True)

    async def execute(ctx: Any) -> Any:
        from qodalis_cli_server_abstractions import FlowStepPort

        return FlowStepPort(port="out", output={})

    h.flows.registry.register(FlowStepType(type="acme.both", title="Both", group="acme", ports=["out", "error"], config_schema={"type": "object", "properties": {}}, execute=execute), "acme")
    h.flows.registry.register(FlowStepType(type="acme.branchy", title="Branchy", group="acme", ports=["yes", "no"], config_schema={"type": "object", "properties": {}}, execute=execute), "acme")
    types = [k["type"] for k in h.definitions.kinds() if k["available"]]
    assert {"command", "http", "flow", "action.notify", "action.publishEvent", "acme.both"} <= set(types)
    for never in ("action.command", "action.http", "acme.branchy", "control.set", "control.if", "trigger.manual", "trigger.event"):
        assert never not in types
    assert len([t for t in types if t in ("command", "http")]) == 2


async def test_every_kind_carries_its_group_and_the_permissions_a_job_of_that_kind_needs():
    h = await build(True)
    kinds = {k["type"]: k for k in h.definitions.kinds()}
    assert kinds["command"]["requiredPermissions"] == [] and "group" not in kinds["command"]
    assert kinds["http"]["requiredPermissions"] == ["http:request"]
    assert kinds["flow"]["requiredPermissions"] == ["flows:run"]
    assert (kinds["action.publishEvent"]["group"], kinds["action.publishEvent"]["requiredPermissions"]) == ("action", ["events:publish"])
    assert (kinds["jobs.trigger"]["group"], kinds["jobs.trigger"]["requiredPermissions"]) == ("Jobs", ["jobs:manage"])


async def test_a_control_or_trigger_type_action_command_and_action_http_are_refused_as_a_kind():
    from .test_jobs_definitions_service import rejects

    h = await build(True)
    for kind in ("control.set", "trigger.manual", "action.command", "action.http"):
        await rejects(h.definitions.create(SYSTEM_JOBS_CALLER, {"definition": job(f"bad-{kind.replace('.', '-')}", {"type": kind, "with": {}})}), code="invalid_definition")


async def test_action_notify_raises_its_notification_with_templates_over_job_run_and_params_the_key_names_the_job():
    h = await build(True)
    await h.definitions.create(SYSTEM_JOBS_CALLER, {"definition": job("tell", {"type": "action.notify", "with": {"severity": "warning", "title": "From {{ job.name }}", "message": "Hello {{ params.who }} (run {{ run.id }})"}},
                                                                    permissions=[], params=[{"name": "who", "type": "string", "default": "team"}])})
    await h.scheduler.trigger("def:tell", {"who": "Ana"})
    run = await finished(h, "tell")
    assert run.status == "completed"
    note = h.cli.notifications.get("flows:job:tell:action.notify")
    assert note is not None and note["severity"] == "warning" and note["title"] == "From tell"
    assert note["message"] == f"Hello Ana (run {run.id})"


async def test_action_publish_event_publishes_with_the_source_of_the_plugin_that_publishes_it_the_run_as_correlation_id_and_one_hop():
    h = await build(True)
    seen: list[Any] = []
    h.cli.event_bus.subscribe("billing:*", lambda e: seen.append(e))
    await h.definitions.create(SYSTEM_JOBS_CALLER, {"definition": job("announce", {"type": "action.publishEvent", "with": {"event": "billing:nightly", "data": {"job": "{{ job.name }}", "n": "{{ params.n }}"}}},
                                                                        permissions=["events:publish"], params=[{"name": "n", "type": "number", "default": 3}])})
    await h.scheduler.trigger("def:announce")
    run = await finished(h, "announce")
    assert run.status == "completed"
    assert len(seen) == 1
    e = seen[0]
    assert (e.type, e.source, e.hops, e.correlation_id, e.data) == ("billing:nightly", e.source, 1, run.id, {"job": "announce", "n": 3})
    # the bus stamps the source of the plugin that publishes it (the flows plugin runs the step)
    assert "flows" in e.source


async def test_a_job_whose_permissions_do_not_cover_the_action_is_an_issue_at_save():
    from .test_jobs_definitions_service import rejects

    h = await build(True)
    await rejects(h.definitions.create(SYSTEM_JOBS_CALLER, {"definition": job("no-perm", {"type": "action.publishEvent", "with": {"event": "a:b"}}, permissions=[])}), code="invalid_definition")


async def test_an_on_event_job_reads_event_type_and_event_data_params_and_event_work_without_the_flows_plugin():
    h = await build(False)
    await h.definitions.create(SYSTEM_JOBS_CALLER, {"definition": job("on-ping", {"type": "command", "commands": ["echo {{ event.type }} {{ event.data.n }}"]}, onEvent="ping:*")})
    await h.cli.event_bus.publish("ping:one", {"n": 5})
    await finished(h, "on-ping")
    assert h.ran == ["echo ping:one 5"]


async def test_secrets_in_a_job_need_the_flows_plugin_and_are_masked_in_the_log_with_it():
    from .test_jobs_definitions_service import rejects

    without = await build(False)
    await rejects(without.definitions.create(SYSTEM_JOBS_CALLER, {"definition": job("s", {"type": "command", "commands": ["echo {{ secrets.desk }}"]})}), code="flows_required")
    h = await build(True)
    await h.definitions.create(SYSTEM_JOBS_CALLER, {"definition": job("s", {"type": "command", "commands": ["echo {{ secrets.desk }}"]})})
    result = await h.definitions.test(SYSTEM_JOBS_CALLER, "s")
    assert result["status"] == "completed"
    text = json.dumps(result["logs"])
    assert "desk-token-4711" not in text and "$ echo " in text


async def test_a_flow_job_passes_its_templated_input_jobs_trigger_passes_params_to_another_job():
    h = await build(True)
    definition = {"schema": 1, "nodes": [{"id": "trigger", "type": "trigger.manual", "config": {}}, {"id": "say", "type": "action.command", "config": {"command": "echo flow {{ trigger.input.who }}"}},
                                         {"id": "done", "type": "control.end", "config": {}}],
                  "edges": [{"id": "e1", "from": "trigger", "to": "say", "port": "out"}, {"id": "e2", "from": "say", "to": "done", "port": "out"}], "permissions": ["commands:execute"]}
    await h.flows.service.create(SYSTEM_CALLER, {"name": "hello", "definition": definition})
    await h.flows.service.publish(SYSTEM_CALLER, "hello", {})
    await h.definitions.create(SYSTEM_JOBS_CALLER, {"definition": job("j-hello", {"type": "flow", "flow": "hello", "input": {"who": "{{ params.who }}"}}, permissions=["flows:run"],
                                                                        params=[{"name": "who", "type": "string", "default": "Ana"}])})
    assert (await h.definitions.test(SYSTEM_JOBS_CALLER, "j-hello"))["status"] == "completed"
    assert "echo flow Ana" in h.ran
    await h.definitions.create(SYSTEM_JOBS_CALLER, {"definition": job("greeter", {"type": "command", "commands": ["echo hi {{ params.name }}"]}, params=[{"name": "name", "type": "string", "default": "w"}])})
    await h.definitions.create(SYSTEM_JOBS_CALLER, {"definition": job("via-step", {"type": "jobs.trigger", "with": {"job": "greeter", "wait": True, "params": {"name": "Step {{ params.n }}"}}},
                                                                        permissions=["jobs:manage"], params=[{"name": "n", "type": "number", "default": 1}])})
    assert (await h.definitions.test(SYSTEM_JOBS_CALLER, "via-step"))["status"] == "completed"
    assert "echo hi Step 1" in h.ran


async def test_a_job_reads_secrets_only_as_bare_references_and_only_in_its_command_and_http_kinds():
    h = await build(True)

    async def create(name: str, run: dict) -> Any:
        return await h.definitions.create(SYSTEM_JOBS_CALLER, {"definition": job(name, run, permissions=["flows:run", "http:request"])})

    with pytest.raises(Exception) as info:
        await create("s1", {"type": "command", "commands": ["echo {{ upper(secrets.desk) }}"]})
    assert "secret_expression" in json.dumps(getattr(info.value, "details", {}), default=str)
    with pytest.raises(Exception) as info:
        await create("s2", {"type": "flow", "flow": "x", "input": {"k": "{{ secrets.desk }}"}})
    assert "secret_not_allowed" in json.dumps(getattr(info.value, "details", {}), default=str)
    await create("s3", {"type": "http", "url": "https://example.test/x", "headers": {"A": "{{ secrets.desk }}"}})


async def test_a_command_job_puts_a_parameter_into_its_word_and_refuses_one_that_would_be_a_flag():
    h = await build(True)
    await h.definitions.create(SYSTEM_JOBS_CALLER, {"definition": job("j-words", {"type": "command", "commands": ["echo {{ params.who }}"]}, params=[{"name": "who", "type": "string", "default": "Ana Maria"}])})
    result = await h.definitions.test(SYSTEM_JOBS_CALLER, "j-words")
    assert result["status"] == "completed"
    await h.definitions.create(SYSTEM_JOBS_CALLER, {"definition": job("j-flag", {"type": "command", "commands": ["echo {{ params.who }}"]}, params=[{"name": "who", "type": "string", "default": "--all"}])})
    flag = await h.definitions.test(SYSTEM_JOBS_CALLER, "j-flag")
    assert flag["status"] == "failed" and "cannot be a flag" in json.dumps(flag)
