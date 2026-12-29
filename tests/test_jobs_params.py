"""Parameters and templates of runtime jobs (contract section 7b), on a server WITHOUT the flows plugin, and code jobs that declare params."""

from __future__ import annotations

import json
import time
from typing import Any

from qodalis_server.mcp import McpCallContext
from qodalis_server_jobs.definitions.mcp import JobDefinitionsMcpToolProvider
from qodalis_server_jobs.definitions.model import canonicalize_job, validate_job

from .command_helpers import run_command
from .jobs_helpers import SYSTEM_JOBS_CALLER, V1, jobs_rig

GREET = {"name": "greet", "params": [{"name": "name", "type": "string", "default": "world"}], "permissions": ["commands:execute"], "run": {"type": "command", "commands": ["echo Hello, {{ params.name }}"]}}


def call(r: Any, fn: Any, *args: Any, **kwargs: Any) -> Any:
    return r.client.portal.call(lambda: fn(*args, **kwargs))


def runs(r: Any, job_id: str, limit: int = 10) -> list[Any]:
    from qodalis_server_abstractions.jobs import JobExecutionQuery

    items, _ = call(r, r.jobs.scheduler.query_executions, JobExecutionQuery(job_ids=[job_id], limit=limit))
    return list(items)


def wait_run(r: Any, job_id: str, count: int = 1) -> Any:
    for _ in range(200):
        done = [e for e in runs(r, job_id) if e.status != "running"]
        if len(done) >= count:
            return done[0]
        time.sleep(0.025)
    raise AssertionError("the run did not finish")


def test_a_template_reads_params_job_and_run_a_trigger_gives_values_the_defaults_fill_the_rest_the_run_records_them() -> None:
    with jobs_rig(mcp=True) as r:
        call(r, r.jobs.definitions.create, SYSTEM_JOBS_CALLER, {"definition": GREET})
        assert r.client.get(f"{V1}/jobs/def:greet").json()["params"] == [{"name": "name", "type": "string", "default": "world"}]
        assert r.client.post(f"{V1}/jobs/def:greet/trigger", json={}).status_code == 200
        wait_run(r, "def:greet")
        assert r.h.ran == ["echo Hello, world"]
        second = r.client.post(f"{V1}/jobs/def:greet/trigger", json={"params": {"name": "Ana"}})
        assert second.status_code == 200
        run = wait_run(r, "def:greet", 2)
        assert r.h.ran == ["echo Hello, world", "echo Hello, Ana"]
        stored = call(r, r.jobs.scheduler.storage.get_execution, runs(r, "def:greet")[0].id)
        assert stored.properties["params"] == {"name": "Ana"} and stored.properties["kind"] == "command"
        assert run is not None


def test_a_trigger_with_wrong_values_is_400_invalid_input_with_the_field_a_job_without_params_takes_none() -> None:
    with jobs_rig() as r:
        call(r, r.jobs.definitions.create, SYSTEM_JOBS_CALLER, {"definition": {**GREET, "params": [{"name": "count", "type": "number", "required": True}]}})
        bad = r.client.post(f"{V1}/jobs/def:greet/trigger", json={"params": {"count": "x"}})
        assert [bad.status_code, bad.json()["code"], bad.json()["field"]] == [400, "invalid_input", "count"]
        missing = r.client.post(f"{V1}/jobs/def:greet/trigger", json={"params": {}})
        assert [missing.status_code, missing.json()["field"]] == [400, "count"]
        call(r, r.jobs.definitions.create, SYSTEM_JOBS_CALLER, {"definition": {"name": "plain", "run": {"type": "command", "commands": ["echo x"]}, "permissions": ["commands:execute"]}})
        extra = r.client.post(f"{V1}/jobs/def:plain/trigger", json={"params": {"a": 1}})
        assert [extra.status_code, extra.json()["field"]] == [400, "a"]
        assert r.client.post(f"{V1}/jobs/def:plain/trigger", json={}).status_code == 200
        notobj = r.client.post(f"{V1}/jobs/def:plain/trigger", json={"params": [1]})
        assert [notobj.status_code, notobj.json()["code"]] == [400, "invalid_input"]


def test_the_test_route_and_the_terminal_take_params_the_log_shows_the_rendered_command() -> None:
    with jobs_rig() as r:
        call(r, r.jobs.definitions.create, SYSTEM_JOBS_CALLER, {"definition": GREET})
        tested = call(r, r.jobs.definitions.test, SYSTEM_JOBS_CALLER, "greet", {"params": {"name": "Test"}})
        assert tested["status"] == "completed" and "$ echo Hello, Test" in [x["message"] for x in tested["logs"]]
        from qodalis_server_jobs.definitions.errors import JobDefinitionError

        try:
            call(r, r.jobs.definitions.test, SYSTEM_JOBS_CALLER, "greet", {"params": {"nope": 1}})
            raise AssertionError("expected a refusal")
        except JobDefinitionError as err:
            assert (err.status, err.code, err.field) == (400, "invalid_input", "nope")
        term = run_command(r.client, r.cli, """jobs trigger greet --params '{"name":"Term"}' --json""")
        assert json.loads(term.text)["ok"] is True and json.loads(term.text)["id"] == "def:greet"
        assert run_command(r.client, r.cli, """jobs trigger greet --params '{"name":5}'""").exit_code == 1
        via_test = run_command(r.client, r.cli, """jobs definitions test greet --params '{"name":"T2"}' --json""")
        assert "$ echo Hello, T2" in [x["message"] for x in json.loads(via_test.text)["logs"]]


def test_mcp_jobs_trigger_and_jobs_definitions_test_take_params() -> None:
    from qodalis_server_jobs.mcp_tools import JobsMcpToolProvider

    with jobs_rig(mcp=True) as r:
        call(r, r.jobs.definitions.create, SYSTEM_JOBS_CALLER, {"definition": GREET})
        ctx = McpCallContext(auth=type("A", (), {"user_id": "r", "user_name": "r", "permissions": ["*"], "can": lambda self, p: True})())
        test = next(t for t in JobDefinitionsMcpToolProvider(r.jobs.definitions).get_tools(ctx) if t.name == "jobs_definitions_test")
        result = call(r, test.call, {"name": "greet", "params": {"name": "Mcp"}}, ctx)
        assert result.is_error is False and "echo Hello, Mcp" in json.dumps(result.structured)
        assert "echo Hello, Mcp" in r.h.ran
        trigger = next(t for t in JobsMcpToolProvider(r.jobs.scheduler).get_tools(ctx) if t.name == "jobs_trigger")
        assert "params" in trigger.input_schema["properties"]
        assert call(r, trigger.call, {"id": "def:greet", "params": {"name": "Trig"}}, ctx).is_error is False
        wait_run(r, "def:greet")
        bad = call(r, trigger.call, {"id": "def:greet", "params": {"zzz": 1}}, ctx)
        assert bad.is_error is True and "zzz" in bad.text


def test_a_code_job_declares_params_and_gets_the_checked_values_in_its_context() -> None:
    from qodalis_server_abstractions.jobs import QdJobOptions, IQdJob

    seen: list[dict[str, Any]] = []

    class WithParams(IQdJob):
        @property
        def params(self) -> list[dict]:
            return [{"name": "n", "type": "number", "default": 2}]

        async def execute_async(self, context: Any, cancellation_event: Any) -> None:
            seen.append(context.params)

    with jobs_rig() as r:
        r.jobs.scheduler.register(WithParams(), QdJobOptions(id="code-job", name="code-job", description="x", max_retries=0))
        assert r.client.get(f"{V1}/jobs/code-job").json()["params"] == [{"name": "n", "type": "number", "default": 2}]
        call(r, r.jobs.scheduler.trigger, "code-job")
        wait_run(r, "code-job")
        call(r, r.jobs.scheduler.trigger, "code-job", {"n": 7})
        wait_run(r, "code-job", 2)
        assert seen == [{"n": 2}, {"n": 7}]


# -- definition rules for params and templates ---------------------------------------------------------------------------

BASE = {"name": "a", "permissions": ["commands:execute"], "run": {"type": "command", "commands": ["echo x"]}}


def test_params_are_validated_like_the_shared_list_a_required_parameter_without_a_default_is_an_issue_on_a_scheduled_interval_or_event_job() -> None:
    def check(d: dict[str, Any]) -> list[str]:
        return [e["field"] for e in validate_job(canonicalize_job(d), None)]

    assert check({**BASE, "params": [{"name": "Bad", "type": "string"}]}) == ["params.0.name"]
    required = {"name": "n", "type": "string", "required": True}
    assert check({**BASE, "params": [required]}) == []
    assert check({**BASE, "interval": "1m", "params": [required]}) == ["params.0.required"]
    assert check({**BASE, "schedule": "* * * * *", "params": [required]}) == ["params.0.required"]
    assert check({**BASE, "onEvent": "user:*", "params": [required]}) == ["params.0.required"]
    assert check({**BASE, "interval": "1m", "params": [{**required, "default": "x"}]}) == []


def test_templates_a_wrong_one_is_an_issue_unknown_roots_are_issues_event_only_on_an_on_event_job_secrets_need_the_flows_plugin() -> None:
    def check(run: dict[str, Any], **extra: Any) -> list[list[str]]:
        return [[e["code"], e["field"]] for e in validate_job(canonicalize_job({**BASE, **extra, "run": run}), None)]

    assert check({"type": "command", "commands": ["echo {{ job.name }} {{ run.id }} {{ params.x }}"]}) == []
    assert check({"type": "command", "commands": ["echo {{ "]}) == [["invalid_expression", "run.commands.0"]]
    assert check({"type": "command", "commands": ["echo {{ vars.x }}"]}) == [["invalid_expression", "run.commands.0"]]
    assert check({"type": "command", "commands": ["echo {{ event.data.a }}"]}) == [["invalid_expression", "run.commands.0"]]
    assert check({"type": "command", "commands": ["echo {{ event.data.a }}"]}, onEvent="user:*") == []
    assert check({"type": "command", "commands": ["echo {{ secrets.k }}"]}) == [["flows_required", "run.commands.0"]]


def test_yaml_params_is_written_after_permissions_and_read_back_the_file_job_of_the_spec() -> None:
    with jobs_rig() as r:
        yaml = ("name: greet\npermissions: [commands:execute]\nparams:\n  - name: name\n    title: Name\n    type: string\n    default: world\nrun:\n  type: command\n  commands:\n"
                "    - echo Hello, {{ params.name }}\n")
        checked = call(r, r.jobs.definitions.yaml_check, SYSTEM_JOBS_CALLER, {"yaml": yaml})
        assert checked["errors"] == []
        assert checked["jobs"][0]["definition"]["params"] == [{"name": "name", "title": "Name", "type": "string", "default": "world"}]
        call(r, r.jobs.definitions.create, SYSTEM_JOBS_CALLER, {"definition": checked["jobs"][0]["definition"]})
        out = call(r, r.jobs.definitions.to_yaml, SYSTEM_JOBS_CALLER, {"ids": ["greet"]})
        assert out["yaml"] == ("name: greet\npermissions: [commands:execute]\nparams:\n  - name: name\n    title: Name\n    type: string\n    default: world\nrun:\n  type: command\n"
                               '  commands: ["echo Hello, {{ params.name }}"]\n')
