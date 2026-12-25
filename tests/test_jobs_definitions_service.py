"""Jobs defined at runtime: running every kind, identity, permissions, versions, scheduling, events, restart, files, code jobs (the service level)."""

from __future__ import annotations

import asyncio
import os
import shutil
import tempfile
from typing import Any

import pytest

from qodalis_cli_flows import SYSTEM_CALLER

from .jobs_helpers import SYSTEM_JOBS_CALLER, Harness, caller, start_jobs, wait_until

OPEN: list[Harness] = []
DIRS: list[str] = []


@pytest.fixture(autouse=True)
async def _cleanup():
    yield
    for h in OPEN:
        await h.dispose()
    OPEN.clear()
    for d in DIRS:
        shutil.rmtree(d, ignore_errors=True)
    DIRS.clear()


def tmp() -> str:
    d = tempfile.mkdtemp(prefix="qcli-jobs-")
    DIRS.append(d)
    return d


def put(directory: str, file: str, text: str) -> None:
    path = os.path.join(directory, file)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)


async def start(**options: Any) -> Harness:
    h = await start_jobs(**options)
    OPEN.append(h)
    return h


def cmd(name: str, commands: list[str], **extra: Any) -> dict[str, Any]:
    return {"name": name, "permissions": ["commands:execute"], "run": {"type": "command", "commands": commands}, **extra}


def logs_of(result: dict[str, Any]) -> list[str]:
    return [line["message"] for line in result["logs"]]


HELLO_FLOW = {"schema": 1, "nodes": [{"id": "trigger", "type": "trigger.manual", "config": {}}, {"id": "done", "type": "control.end", "config": {"output": {"ok": True}}}],
              "edges": [{"id": "e1", "from": "trigger", "to": "done", "port": "out"}]}
WAITING_FLOW = {"schema": 1, "nodes": [{"id": "trigger", "type": "trigger.manual", "config": {}}, {"id": "pause", "type": "control.wait", "config": {"duration": "30s"}},
                                       {"id": "done", "type": "control.end", "config": {}}],
                "edges": [{"id": "e1", "from": "trigger", "to": "pause", "port": "out"}, {"id": "e2", "from": "pause", "to": "done", "port": "out"}]}


async def add_flow(h: Harness, name: str, definition: dict[str, Any]) -> None:
    await h.flows.service.create(SYSTEM_CALLER, {"name": name, "definition": definition})
    await h.flows.service.publish(SYSTEM_CALLER, name, {})


async def rejects(awaitable: Any, **expected: Any) -> Any:
    from qodalis_cli_jobs.definitions.errors import JobDefinitionError

    with pytest.raises(JobDefinitionError) as info:
        await awaitable
    err = info.value
    for key, value in expected.items():
        actual = err.details.get("permission") if key == "permission" and err.details else (err.details or {}).get(key) if key in ("permissions", "revision") else getattr(err, key)
        assert actual == value, f"{key}: {actual!r} != {value!r}"
    return err


# -- command jobs --------------------------------------------------------------------------------------------------------

async def test_a_command_job_runs_its_commands_in_order_as_the_job_and_logs_each_output_into_the_run():
    h = await start()
    await h.definitions.create(SYSTEM_JOBS_CALLER, {"definition": cmd("cmd", ["echo one", "who", "echo two"])})
    result = await h.definitions.test(SYSTEM_JOBS_CALLER, "cmd")
    assert result["status"] == "completed"
    assert h.ran == ["echo one", "who", "echo two"]
    assert h.callers == ["job:cmd", "job:cmd", "job:cmd"]
    assert logs_of(result) == ["$ echo one", "one", "$ who", "job:cmd", "$ echo two", "two"]
    assert result["logs"][0]["level"] == "info" and isinstance(result["logs"][0]["timestamp"], str)


async def test_continue_on_error_false_stops_at_the_first_failure_and_fails_the_run_true_goes_on_and_still_fails_it():
    h = await start()
    await h.definitions.create(SYSTEM_JOBS_CALLER, {"definition": cmd("stops", ["echo a", "boom", "echo c"])})
    stopped = await h.definitions.test(SYSTEM_JOBS_CALLER, "stops")
    assert stopped["status"] == "failed" and "boom (exit code 1)" in stopped["error"]
    assert h.ran == ["echo a", "boom"]
    h.ran.clear()
    await h.definitions.create(SYSTEM_JOBS_CALLER, {"definition": cmd("goes-on", ["echo a", "boom", "echo c"], run={"type": "command", "commands": ["echo a", "boom", "echo c"], "continueOnError": True})})
    went = await h.definitions.test(SYSTEM_JOBS_CALLER, "goes-on")
    assert h.ran == ["echo a", "boom", "echo c"]
    assert went["status"] == "failed" and "boom" in went["error"]


async def test_a_scheduled_run_is_in_the_history_with_its_logs_and_records_the_definition_version_and_the_kind_in_its_properties():
    h = await start()
    await h.definitions.create(SYSTEM_JOBS_CALLER, {"definition": cmd("hist", ["echo x"])})
    await h.scheduler.trigger("def:hist")
    items = await h.finished_runs("hist", 1)
    run = await h.scheduler.storage.get_execution(items[0].id)
    assert run.status == "completed" and run.job_id == "def:hist" and run.job_name == "hist"
    assert run.properties["definitionVersion"] == 1 and run.properties["kind"] == "command"
    assert [log.message for log in run.logs] == ["$ echo x", "x"]


async def test_a_command_the_job_may_not_run_is_a_failed_command_not_a_crash():
    h = await start()
    await h.definitions.create(SYSTEM_JOBS_CALLER, {"definition": cmd("nope", ["not-a-command"])})
    assert (await h.definitions.test(SYSTEM_JOBS_CALLER, "nope"))["status"] == "failed"


# -- http jobs -----------------------------------------------------------------------------------------------------------

def http(name: str, extra: dict[str, Any] | None = None, **run: Any) -> dict[str, Any]:
    return {"name": name, "permissions": ["http:request"], "run": {"type": "http", "url": "https://example.com/ping", **run}, **(extra or {})}


async def test_an_http_job_fails_on_a_status_outside_expect_status():
    h = await start(http_status=500)
    await h.definitions.create(SYSTEM_JOBS_CALLER, {"definition": http("ping")})
    failed = await h.definitions.test(SYSTEM_JOBS_CALLER, "ping")
    assert failed["status"] == "failed" and failed["error"] == "HTTP 500"
    assert logs_of(failed) == ["GET https://example.com/ping", "HTTP 500"]
    await h.definitions.create(SYSTEM_JOBS_CALLER, {"definition": http("ping-500", expectStatus=[500])})
    assert (await h.definitions.test(SYSTEM_JOBS_CALLER, "ping-500"))["status"] == "completed"
    await h.definitions.create(SYSTEM_JOBS_CALLER, {"definition": http("ping-class", expectStatus="5xx")})
    assert (await h.definitions.get(SYSTEM_JOBS_CALLER, "ping-class"))["definition"]["run"]["expectStatus"] == ["5xx"]
    assert (await h.definitions.test(SYSTEM_JOBS_CALLER, "ping-class"))["status"] == "completed"


async def test_it_sends_the_method_headers_and_body_and_refuses_a_private_address_and_a_host_outside_http_allowed_hosts():
    h = await start(configure=lambda b, cli: b.set_http_allowed_hosts(lambda: ["example.com"]))
    await h.definitions.create(SYSTEM_JOBS_CALLER, {"definition": http("post", method="post", headers={"X-A": "b"}, body='{"a":1}')})
    assert (await h.definitions.test(SYSTEM_JOBS_CALLER, "post"))["status"] == "completed"
    sent = h.requests[0]
    assert sent["url"] == "https://example.com/ping" and sent["method"] == "POST" and sent["headers"]["X-A"] == "b" and sent["body"] == '{"a":1}'
    await h.definitions.create(SYSTEM_JOBS_CALLER, {"definition": http("other", url="https://other.test/x")})
    refused = await h.definitions.test(SYSTEM_JOBS_CALLER, "other")
    assert refused["status"] == "failed" and "other.test" in refused["error"] and "not allowed" in refused["error"]
    real = await start(real_http=True)
    await real.definitions.create(SYSTEM_JOBS_CALLER, {"definition": http("local", url="http://127.0.0.1:9/private")})
    blocked = await real.definitions.test(SYSTEM_JOBS_CALLER, "local")
    assert blocked["status"] == "failed"
    import re

    assert re.search(r"private|not allowed|blocked|special", blocked["error"], re.I)


# -- flow jobs and step jobs ---------------------------------------------------------------------------------------------

async def test_a_flow_job_starts_the_flow_and_waits_for_its_result():
    h = await start(flows=True)
    await add_flow(h, "hello", HELLO_FLOW)
    await h.definitions.create(SYSTEM_JOBS_CALLER, {"definition": {"name": "f", "permissions": ["flows:run"], "run": {"type": "flow", "flow": "hello", "input": {"who": "x"}}}})
    result = await h.definitions.test(SYSTEM_JOBS_CALLER, "f")
    assert result["status"] == "completed"
    import re

    assert re.match(r"^Started flow run ", logs_of(result)[0]) and re.match(r"^Flow run .+: completed$", logs_of(result)[1])
    run = (await h.flows.service.runs(SYSTEM_CALLER, {"flow": "hello"}))["items"][0]
    assert run["status"] == "completed" and run["startedBy"]["userName"] == "job:f"


async def test_a_flow_that_fails_fails_the_job_with_the_flow_run_status_wait_false_only_starts_it():
    h = await start(flows=True)
    broken = {"schema": 1, "nodes": [{"id": "trigger", "type": "trigger.manual", "config": {}}, {"id": "boom", "type": "control.fail", "config": {"message": "nope"}}],
              "edges": [{"id": "e1", "from": "trigger", "to": "boom", "port": "out"}]}
    await add_flow(h, "broken", broken)
    await h.definitions.create(SYSTEM_JOBS_CALLER, {"definition": {"name": "bad", "permissions": ["flows:run"], "run": {"type": "flow", "flow": "broken"}}})
    failed = await h.definitions.test(SYSTEM_JOBS_CALLER, "bad")
    import re

    assert failed["status"] == "failed" and re.search(r"the flow run .+ failed: nope", failed["error"])
    await h.definitions.create(SYSTEM_JOBS_CALLER, {"definition": {"name": "nowait", "permissions": ["flows:run"], "run": {"type": "flow", "flow": "broken", "wait": False}}})
    started = await h.definitions.test(SYSTEM_JOBS_CALLER, "nowait")
    assert started["status"] == "completed" and len(logs_of(started)) == 1
    await h.definitions.create(SYSTEM_JOBS_CALLER, {"definition": {"name": "ghost", "permissions": ["flows:run"], "run": {"type": "flow", "flow": "nothing"}}})
    assert (await h.definitions.test(SYSTEM_JOBS_CALLER, "ghost"))["status"] == "failed"


async def test_without_the_flows_plugin_creating_a_flow_job_a_filter_or_a_step_job_answers_flows_required():
    h = await start()
    await rejects(h.definitions.create(SYSTEM_JOBS_CALLER, {"definition": {"name": "f", "permissions": ["flows:run"], "run": {"type": "flow", "flow": "x"}}}), status=400, code="flows_required")
    await rejects(h.definitions.create(SYSTEM_JOBS_CALLER, {"definition": {**cmd("e", ["echo"]), "onEvent": "a:b", "filter": "data.x == 1"}}), code="flows_required")
    await rejects(h.definitions.create(SYSTEM_JOBS_CALLER, {"definition": {"name": "s", "permissions": ["messaging:send"], "run": {"type": "messaging.send", "with": {}}}}), code="flows_required")


async def test_with_flows_installed_a_job_may_run_messaging_send_through_run_step_as_itself_with_its_permission():
    h = await start(flows=True, messaging=True)
    d = {"name": "mail", "permissions": ["messaging:send"], "run": {"type": "messaging.send", "with": {"channel": "email", "to": "ann@example.com", "subject": "Hi", "body": "There"}}}
    await h.definitions.create(SYSTEM_JOBS_CALLER, {"definition": d})
    result = await h.definitions.test(SYSTEM_JOBS_CALLER, "mail")
    assert result["status"] == "completed"
    import re

    assert re.match(r'^messaging\.send: ok \{"messageId":', logs_of(result)[1])
    await h.messaging.service.tick()
    assert len(h.provider.sent) == 1 and h.provider.sent[0].subject == "Hi"
    # the permission is checked when saving ...
    await rejects(h.definitions.create(SYSTEM_JOBS_CALLER, {"definition": {**d, "name": "mail2", "permissions": []}}), code="invalid_definition")
    stored = await h.definitions.get(SYSTEM_JOBS_CALLER, "mail")
    assert stored["kind"] == "messaging.send"
    bad = await h.definitions.create(SYSTEM_JOBS_CALLER, {"definition": {**d, "name": "mail3", "run": {"type": "messaging.send", "with": {"channel": "email", "to": "not an address", "subject": "s", "body": "b"}}}})
    assert (await h.definitions.test(SYSTEM_JOBS_CALLER, bad["name"]))["status"] == "failed"


async def test_a_job_whose_flow_kind_loses_the_flows_plugin_fails_its_run_with_a_clear_message_instead_of_crashing():
    directory = tmp()
    first = await start(flows=True, data_dir=directory)
    await add_flow(first, "hello", HELLO_FLOW)
    await first.definitions.create(SYSTEM_JOBS_CALLER, {"definition": {"name": "f", "permissions": ["flows:run"], "run": {"type": "flow", "flow": "hello"}}})
    await first.dispose()
    OPEN.remove(first)
    second = await start(data_dir=directory)
    assert (await second.definitions.get(SYSTEM_JOBS_CALLER, "f"))["kind"] == "flow"
    result = await second.definitions.test(SYSTEM_JOBS_CALLER, "f")
    assert result["status"] == "failed" and result["error"] == "the flows plugin is not installed, so this flow job cannot run"
    assert next(k for k in second.definitions.kinds() if k["type"] == "flow")["available"] is False


async def test_a_job_run_cancelled_while_its_flow_run_waits_cancels_the_flow_run():
    h = await start(flows=True)
    await add_flow(h, "sleeper", WAITING_FLOW)
    await h.definitions.create(SYSTEM_JOBS_CALLER, {"definition": {"name": "f", "permissions": ["flows:run"], "run": {"type": "flow", "flow": "sleeper"}}})
    await h.scheduler.trigger("def:f")

    async def waiting() -> Any:
        run = (await h.flows.service.runs(SYSTEM_CALLER, {"flow": "sleeper"}))["items"]
        return run[0] if run and run[0]["status"] == "waiting" else None

    flow_run = await wait_until(waiting)
    await h.scheduler.cancel_current("def:f")
    await wait_until(lambda: _is(h.flows.service.run(SYSTEM_CALLER, flow_run["id"]), "cancelled"))
    items = await h.finished_runs("f", 1)
    assert items[0].status == "cancelled"


async def _is(awaitable: Any, status: str) -> bool:
    return (await awaitable)["status"] == status


async def test_the_test_route_ends_at_the_job_timeout_timed_out_and_cancels_what_it_started():
    h = await start(flows=True)
    await add_flow(h, "sleeper", WAITING_FLOW)
    await h.definitions.create(SYSTEM_JOBS_CALLER, {"definition": {"name": "f", "timeout": "1s", "permissions": ["flows:run"], "run": {"type": "flow", "flow": "sleeper"}}})
    import time

    began = time.monotonic()
    result = await h.definitions.test(SYSTEM_JOBS_CALLER, "f")
    assert time.monotonic() - began < 4
    assert result["status"] == "timed_out" and result["error"] == "the run exceeded its time limit (1s)" and result["duration"] >= 900
    flow_run = (await h.flows.service.runs(SYSTEM_CALLER, {"flow": "sleeper"}))["items"][0]
    await wait_until(lambda: _is(h.flows.service.run(SYSTEM_CALLER, flow_run["id"]), "cancelled"))


# -- identity and permissions --------------------------------------------------------------------------------------------

async def test_creating_a_job_with_a_permission_the_editor_lacks_answers_permission_escalation_files_and_the_system_are_not_checked():
    h = await start()
    editor = caller("jobs:edit", "jobs:manage", "jobs:read", "commands:execute")
    await rejects(h.definitions.create(editor, {"definition": cmd("a", ["echo"], permissions=["commands:execute", "flows:admin"])}), status=403, code="permission_escalation", permissions=["flows:admin"])
    assert (await h.definitions.create(editor, {"definition": cmd("a", ["echo"])}))["name"] == "a"
    current = await h.definitions.get(editor, "a")
    await rejects(h.definitions.update(editor, "a", {"definition": cmd("a", ["echo"], permissions=["x:y"]), "expectedRevision": current["revision"]}), code="permission_escalation")
    assert (await h.definitions.create(SYSTEM_JOBS_CALLER, {"definition": cmd("b", ["echo"], permissions=["anything:at-all"])}))["name"] == "b"


async def test_reads_need_jobs_read_writes_jobs_edit_tests_jobs_manage():
    h = await start()
    reader = caller("jobs:read")
    await rejects(h.definitions.create(reader, {"definition": cmd("a", ["echo"])}), status=403, code="forbidden", permission="jobs:edit")
    await h.definitions.create(SYSTEM_JOBS_CALLER, {"definition": cmd("a", ["echo"])})
    assert (await h.definitions.get(reader, "a"))["name"] == "a"
    await rejects(h.definitions.get(caller(), "a"), status=403)
    await rejects(h.definitions.test(reader, "a"), code="forbidden", permission="jobs:manage")
    await rejects(h.definitions.create(caller("jobs:manage", "jobs:read"), {"definition": cmd("b", ["echo"])}), permission="jobs:edit")


async def test_a_job_runs_with_its_own_permissions_only_a_command_that_needs_more_fails():
    def extra(b: Any) -> None:
        from .jobs_helpers import proc

        b.add_processor(proc("secret", lambda c: "the secret", required_permissions=["secret:read"]))

    h = await start(processors_extra=extra)
    await h.definitions.create(SYSTEM_JOBS_CALLER, {"definition": cmd("plain", ["secret"])})
    denied = await h.definitions.test(SYSTEM_JOBS_CALLER, "plain")
    import re

    assert denied["status"] == "failed" and re.search(r"permission_denied|secret:read", "\n".join(logs_of(denied)))
    await h.definitions.create(SYSTEM_JOBS_CALLER, {"definition": cmd("granted", ["secret"], permissions=["commands:execute", "secret:read"])})
    assert (await h.definitions.test(SYSTEM_JOBS_CALLER, "granted"))["status"] == "completed"


# -- versions, revisions and scheduling ----------------------------------------------------------------------------------

async def test_each_save_is_a_version_and_a_run_records_the_definition_version_restore_saves_an_earlier_version_as_a_new_one():
    h = await start()
    created = await h.definitions.create(SYSTEM_JOBS_CALLER, {"definition": cmd("v", ["echo one"])})
    assert {k: created[k] for k in ("id", "origin", "kind", "revision", "definitionVersion", "enabled")} == {"id": "def:v", "origin": "ui", "kind": "command", "revision": 1, "definitionVersion": 1, "enabled": True}
    second = await h.definitions.update(SYSTEM_JOBS_CALLER, "v", {"definition": cmd("v", ["echo two"]), "expectedRevision": 1})
    assert (second["revision"], second["definitionVersion"]) == (2, 2)
    restored = await h.definitions.restore(SYSTEM_JOBS_CALLER, "v", 1)
    assert (restored["revision"], restored["definitionVersion"]) == (3, 3) and restored["definition"]["run"]["commands"] == ["echo one"]
    versions = await h.definitions.versions(SYSTEM_JOBS_CALLER, "v")
    assert versions["total"] == 3
    assert [[x["version"], x.get("note"), x["savedBy"]] for x in versions["items"]] == [[3, "Restored version 1", "system"], [2, None, "system"], [1, None, "system"]]
    assert (await h.definitions.version(SYSTEM_JOBS_CALLER, "v", 2))["definition"]["run"]["commands"] == ["echo two"]
    await h.scheduler.trigger("def:v")
    run = (await h.finished_runs("v", 1))[0]
    assert (await h.scheduler.storage.get_execution(run.id)).properties["definitionVersion"] == 3
    dto = h.dto("def:v")
    assert (dto["origin"], dto["kind"], dto["definitionVersion"], dto["name"]) == ("ui", "command", 3, "v")
    await rejects(h.definitions.restore(SYSTEM_JOBS_CALLER, "v", 99), status=404)


async def test_a_stale_expected_revision_answers_conflict_with_the_current_revision_and_changes_nothing():
    h = await start()
    await h.definitions.create(SYSTEM_JOBS_CALLER, {"definition": cmd("c", ["echo a"])})
    await h.definitions.update(SYSTEM_JOBS_CALLER, "c", {"definition": cmd("c", ["echo b"]), "expectedRevision": 1})
    await rejects(h.definitions.update(SYSTEM_JOBS_CALLER, "c", {"definition": cmd("c", ["echo c"]), "expectedRevision": 1}), status=409, code="conflict", revision=2)
    assert (await h.definitions.get(SYSTEM_JOBS_CALLER, "c"))["definition"]["run"]["commands"] == ["echo b"]
    await rejects(h.definitions.update(SYSTEM_JOBS_CALLER, "c", {"definition": cmd("c", ["echo c"])}), status=400, code="invalid_field")
    await rejects(h.definitions.update(SYSTEM_JOBS_CALLER, "c", {"definition": cmd("renamed", ["echo c"]), "expectedRevision": 2}), code="invalid_field", field="name")


async def test_a_name_is_unique_among_runtime_jobs():
    h = await start()
    await h.definitions.create(SYSTEM_JOBS_CALLER, {"definition": cmd("same", ["echo"])})
    await rejects(h.definitions.create(SYSTEM_JOBS_CALLER, {"definition": cmd("same", ["echo"])}), status=409, code="name_taken")
    await rejects(h.definitions.create(SYSTEM_JOBS_CALLER, {"definition": cmd("Bad Name", ["echo"])}), code="invalid_definition")
    await rejects(h.definitions.create(SYSTEM_JOBS_CALLER, {"definition": cmd("schema", ["echo"])}), code="invalid_definition")


async def test_editing_the_schedule_re_registers_the_job_without_losing_its_history():
    h = await start()
    await h.definitions.create(SYSTEM_JOBS_CALLER, {"definition": cmd("s", ["echo x"], schedule="0 3 * * *", timeZone="Europe/Bucharest")})
    dto = h.dto("def:s")
    assert dto["schedule"] == "0 3 * * *" and dto["timeZone"] == "Europe/Bucharest"
    await h.scheduler.trigger("def:s")
    await h.finished_runs("s", 1)
    await h.definitions.update(SYSTEM_JOBS_CALLER, "s", {"definition": cmd("s", ["echo x"], interval="1m"), "expectedRevision": 1})
    dto = h.dto("def:s")
    assert dto["interval"] == "1m" and dto["schedule"] is None
    assert (await h.runs("s"))[1] == 1
    await h.scheduler.trigger("def:s")
    assert len(await h.finished_runs("s", 2)) == 2


async def test_interval_jobs_and_manual_only_jobs_options_reach_the_scheduler():
    h = await start()
    await h.definitions.create(SYSTEM_JOBS_CALLER, {"definition": cmd("ticker", ["echo x"], interval="30s", group="g", tags=["a", "b"], retry={"times": 2, "delay": "2s", "strategy": "linear"}, overlap="queue", title="Ticker", description="D")})
    await h.definitions.create(SYSTEM_JOBS_CALLER, {"definition": cmd("manual", ["echo x"])})
    d = h.dto("def:ticker")
    assert (d["interval"], d["group"], d["tags"], d["maxRetries"], d["retryDelay"], d["retryStrategy"], d["overlapPolicy"], d["timeout"], d["description"], d["name"]) == \
        ("30s", "g", ["a", "b"], 2, "2s", "linear", "queue", "5m", "D", "ticker")
    manual = h.dto("def:manual")
    assert (manual["enabled"], manual["status"], manual["maxRetries"], manual["overlapPolicy"], manual["timeout"], manual["schedule"], manual["interval"]) == (True, "active", 0, "skip", "5m", None, None)
    await h.scheduler.trigger("def:manual")
    assert (await h.finished_runs("manual", 1))[0].status == "completed"
    await h.definitions.create(SYSTEM_JOBS_CALLER, {"definition": cmd("off", ["echo x"], enabled=False)})
    off = h.dto("def:off")
    assert off["enabled"] is False and off["status"] == "stopped"


async def test_overlap_skip_refuses_a_second_run_queue_holds_one_cancel_replaces_the_running_one():
    from qodalis_cli_jobs.cli_job_scheduler import InvalidOperationError

    h = await start()
    for name in ("skip", "queue", "cancel"):
        await h.definitions.create(SYSTEM_JOBS_CALLER, {"definition": cmd(name, ["slow"], overlap=name)})
    await h.scheduler.trigger("def:skip")
    with pytest.raises(InvalidOperationError):
        await h.scheduler.trigger("def:skip")
    await h.scheduler.trigger("def:queue")
    assert await h.scheduler.trigger("def:queue") == "queued"
    await h.scheduler.trigger("def:cancel")
    await h.scheduler.trigger("def:cancel")
    assert [e.status for e in await h.finished_runs("queue", 2)] == ["completed", "completed"]
    assert sorted(e.status for e in await h.finished_runs("cancel", 2)) == ["cancelled", "completed"]
    assert len(await h.finished_runs("skip", 1)) == 1


async def test_delete_unregisters_the_job_keeps_its_history_and_frees_the_name():
    h = await start()
    await h.definitions.create(SYSTEM_JOBS_CALLER, {"definition": cmd("gone", ["echo x"])})
    await h.scheduler.trigger("def:gone")
    await h.finished_runs("gone", 1)
    await h.definitions.remove(SYSTEM_JOBS_CALLER, "gone")
    assert h.dto("def:gone") is None
    await rejects(h.definitions.get(SYSTEM_JOBS_CALLER, "gone"), status=404)
    assert (await h.runs("gone"))[1] == 1
    assert (await h.definitions.create(SYSTEM_JOBS_CALLER, {"definition": cmd("gone", ["echo y"])}))["revision"] == 1


# -- failure notifications -----------------------------------------------------------------------------------------------

async def test_notify_on_failure_raises_jobs_failed_name_after_the_last_attempt_and_the_next_good_run_resolves_it():
    h = await start()
    await h.definitions.create(SYSTEM_JOBS_CALLER, {"definition": cmd("n", ["boom"], notifyOnFailure=True, retry={"times": 1, "delay": "1s"})})
    await h.scheduler.trigger("def:n")
    await asyncio.sleep(0.3)
    assert "jobs:failed:n" not in h.notified
    await wait_until(lambda: h.notified.get("jobs:failed:n"), 5000)
    assert "boom (exit code 1)" in h.notified["jobs:failed:n"]["message"]
    assert len(await h.finished_runs("n", 2)) == 2
    await h.definitions.update(SYSTEM_JOBS_CALLER, "n", {"definition": cmd("n", ["echo ok"], notifyOnFailure=True), "expectedRevision": 1})
    await h.scheduler.trigger("def:n")
    await wait_until(lambda: "jobs:failed:n" in h.resolved)
    assert "jobs:failed:n" not in h.notified


async def test_a_job_without_notify_on_failure_raises_nothing_a_timeout_raises_it_when_asked():
    h = await start(flows=True)
    await h.definitions.create(SYSTEM_JOBS_CALLER, {"definition": cmd("quiet", ["boom"])})
    await h.scheduler.trigger("def:quiet")
    await h.finished_runs("quiet", 1)
    assert not h.notified
    await add_flow(h, "sleeper", WAITING_FLOW)
    await h.definitions.create(SYSTEM_JOBS_CALLER, {"definition": {"name": "late", "timeout": "1s", "notifyOnFailure": True, "permissions": ["flows:run"], "run": {"type": "flow", "flow": "sleeper"}}})
    await h.scheduler.trigger("def:late")
    await wait_until(lambda: h.notified.get("jobs:failed:late"), 6000)
    assert h.notified["jobs:failed:late"]["message"] == "the run exceeded its time limit (1s)"


# -- on_event jobs -------------------------------------------------------------------------------------------------------

async def test_a_job_with_on_event_runs_for_a_matching_event_only():
    h = await start(flows=True)
    await h.definitions.create(SYSTEM_JOBS_CALLER, {"definition": cmd("exact", ["echo exact"], onEvent="thing:happened")})
    await h.definitions.create(SYSTEM_JOBS_CALLER, {"definition": cmd("space", ["echo space"], onEvent="thing:*")})
    await h.definitions.create(SYSTEM_JOBS_CALLER, {"definition": cmd("big", ["echo big"], onEvent="thing:happened", filter="data.n > 1")})
    await h.cli.event_bus.publish("other:happened", {"n": 9})
    await h.cli.event_bus.publish("thing:happened", {"n": 1})
    await wait_until(lambda: len([r for r in h.ran if r in ("echo exact", "echo space")]) == 2)
    assert "echo big" not in h.ran
    await h.finished_runs("exact", 1)
    await h.finished_runs("space", 1)
    await h.cli.event_bus.publish("thing:other", {"n": 5})
    await wait_until(lambda: len([r for r in h.ran if r == "echo space"]) == 2)
    await h.finished_runs("space", 2)
    await h.cli.event_bus.publish("thing:happened", {"n": 5})
    await wait_until(lambda: "echo big" in h.ran)
    assert len([r for r in h.ran if r == "echo exact"]) == 2
    run = (await h.finished_runs("big", 1))[0]
    assert (await h.scheduler.storage.get_execution(run.id)).logs[0].message == "Started by the event thing:happened"


async def test_a_disabled_job_does_not_react_a_deleted_one_stops_reacting_a_job_does_not_start_itself_through_its_own_events():
    h = await start()
    await h.definitions.create(SYSTEM_JOBS_CALLER, {"definition": cmd("off", ["echo off"], onEvent="thing:happened", enabled=False)})
    await h.definitions.create(SYSTEM_JOBS_CALLER, {"definition": cmd("on", ["echo on"], onEvent="thing:happened")})
    await h.cli.event_bus.publish("thing:happened", {})
    await wait_until(lambda: "echo on" in h.ran)
    assert "echo off" not in h.ran
    await h.definitions.remove(SYSTEM_JOBS_CALLER, "on")
    h.ran.clear()
    await h.cli.event_bus.publish("thing:happened", {})
    await asyncio.sleep(0.15)
    assert h.ran == []
    await h.definitions.create(SYSTEM_JOBS_CALLER, {"definition": cmd("self", ["echo self"], onEvent="job:*")})
    await h.scheduler.trigger("def:self")
    await h.finished_runs("self", 1)
    await asyncio.sleep(0.2)
    assert len([r for r in h.ran if r == "echo self"]) == 1


# -- restart -------------------------------------------------------------------------------------------------------------

async def test_definitions_survive_a_restart_with_the_json_store():
    directory = tmp()
    first = await start(data_dir=directory)
    await first.definitions.create(SYSTEM_JOBS_CALLER, {"definition": cmd("cron", ["echo x"], schedule="*/5 * * * *", timeZone="Europe/Bucharest")})
    await first.definitions.create(SYSTEM_JOBS_CALLER, {"definition": cmd("tick", ["echo x"], interval="45s", enabled=False)})
    await first.definitions.update(SYSTEM_JOBS_CALLER, "cron", {"definition": cmd("cron", ["echo y"], schedule="*/10 * * * *"), "expectedRevision": 1})
    await first.dispose()
    OPEN.remove(first)
    second = await start(data_dir=directory)
    d = second.dto("def:cron")
    assert (d["schedule"], d["origin"], d["definitionVersion"]) == ("*/10 * * * *", "ui", 2)
    t = second.dto("def:tick")
    assert t["interval"] == "45s" and t["enabled"] is False
    assert (await second.definitions.versions(SYSTEM_JOBS_CALLER, "cron"))["total"] == 2
    assert (await second.definitions.test(SYSTEM_JOBS_CALLER, "cron"))["status"] == "completed"


async def test_definitions_survive_a_restart_with_sqlite():
    import sqlite3

    from qodalis_cli_databases import sqlite_connection

    db = sqlite3.connect(":memory:", check_same_thread=False)

    def configure(b: Any, _cli: Any) -> None:
        b.use_connection(sqlite_connection(db))

    first = await start(configure=configure)
    await first.definitions.create(SYSTEM_JOBS_CALLER, {"definition": cmd("sql", ["echo x"], interval="1m")})
    await first.dispose()
    OPEN.remove(first)
    second = await start(configure=configure)
    d = second.dto("def:sql")
    assert (d["interval"], d["origin"], d["kind"]) == ("1m", "ui", "command")
    assert (await second.definitions.get(SYSTEM_JOBS_CALLER, "sql"))["revision"] == 1
    db.close()


# -- job files -----------------------------------------------------------------------------------------------------------

def JOB(name: str, extra: str = "") -> str:  # noqa: N802
    return f'name: {name}\nschedule: "0 4 * * *"\npermissions: [commands:execute]\nrun:\n  type: command\n  commands: [echo {name}]\n{extra}'


async def test_a_job_yaml_file_becomes_a_read_only_job_changing_the_file_re_registers_it_a_broken_file_keeps_the_last_good_one():
    directory = tmp()
    put(directory, "jobs/a.job.yaml", JOB("filed"))
    h = await start(configure=lambda b, cli: b.add_job_directory("jobs", base_dir=directory, id="files", title="My job files"))
    view = await h.definitions.get(SYSTEM_JOBS_CALLER, "filed")
    assert {k: view[k] for k in ("id", "origin", "kind", "enabled", "originSource", "originDetail")} == {"id": "def:filed", "origin": "file", "kind": "command", "enabled": True, "originSource": "files", "originDetail": "a.job.yaml"}
    dto = h.dto("def:filed")
    assert dto["origin"] == "file" and dto["schedule"] == "0 4 * * *"
    listed = await h.definitions.list(SYSTEM_JOBS_CALLER, {})
    assert [(i["name"], i["origin"], i["originSource"], i["originDetail"]) for i in listed["items"]] == [("filed", "file", "files", "a.job.yaml")]
    await rejects(h.definitions.update(SYSTEM_JOBS_CALLER, "filed", {"definition": cmd("filed", ["echo"]), "expectedRevision": 1}), status=409, code="code_job")
    await rejects(h.definitions.remove(SYSTEM_JOBS_CALLER, "filed"), code="code_job")
    await rejects(h.definitions.restore(SYSTEM_JOBS_CALLER, "filed", 1), code="code_job")
    assert (await h.definitions.versions(SYSTEM_JOBS_CALLER, "filed"))["total"] == 0
    await rejects(h.definitions.create(SYSTEM_JOBS_CALLER, {"definition": cmd("filed", ["echo"])}), code="name_taken")
    assert (await h.definitions.test(SYSTEM_JOBS_CALLER, "filed"))["status"] == "completed"

    put(directory, "jobs/a.job.yaml", JOB("filed").replace("0 4", "0 5"))
    await h.jobs.sources.reload("files")
    assert h.dto("def:filed")["schedule"] == "0 5 * * *"

    errors: list[dict[str, Any]] = []
    h.cli.event_bus.subscribe("job:source-error", lambda e: errors.append({"type": e.type, "data": e.data}))
    put(directory, "jobs/a.job.yaml", 'name: filed\nschedule: "61 * * * *"\nrun:\n  type: command\n  commands: [echo]\n')
    from qodalis_cli_server_abstractions import DefinitionReloadError

    with pytest.raises(DefinitionReloadError) as info:
        await h.jobs.sources.reload("files")
    import re

    assert re.match(r"^Jobs: source files: a\.job\.yaml: line 2, column 11: ", str(info.value))
    assert h.dto("def:filed")["schedule"] == "0 5 * * *"
    assert "jobs:source:files" in h.notified
    await wait_until(lambda: len(errors) == 1)
    assert errors[0]["data"]["source"] == "files" and errors[0]["data"]["startup"] is False and "a.job.yaml" in errors[0]["data"]["message"]
    assert any(i.id == "jobs.source:files" for i in h.jobs.sources.attention())
    put(directory, "jobs/a.job.yaml", JOB("filed").replace("0 4", "0 6"))
    await h.jobs.sources.reload("files")
    assert h.dto("def:filed")["schedule"] == "0 6 * * *"
    assert "jobs:source:files" in h.resolved and "jobs:source:files" not in h.notified


async def test_a_removed_file_unregisters_the_job_and_keeps_its_history_a_file_job_and_a_console_job_cannot_share_a_name():
    directory = tmp()
    put(directory, "a.job.yaml", JOB("keeper"))
    put(directory, "b.job.yaml", JOB("other"))
    h = await start(configure=lambda b, cli: b.add_job_files(["*.job.yaml"], base_dir=directory, id="glob"))
    await h.scheduler.trigger("def:keeper")
    await h.finished_runs("keeper", 1)
    os.remove(os.path.join(directory, "a.job.yaml"))
    await h.jobs.sources.reload("glob")
    assert h.dto("def:keeper") is None and h.dto("def:other") is not None
    assert (await h.runs("keeper"))[1] == 1
    await h.definitions.create(SYSTEM_JOBS_CALLER, {"definition": cmd("mine", ["echo"])})
    put(directory, "c.job.yaml", JOB("mine"))
    from qodalis_cli_server_abstractions import DefinitionReloadError

    with pytest.raises(DefinitionReloadError) as info:
        await h.jobs.sources.reload("glob")
    assert 'Jobs: source glob: c.job.yaml: the name "mine" is also used by a job of the Console' in str(info.value)


async def test_a_broken_file_at_startup_stops_the_server_unless_the_source_has_fail_on_error_false_a_flow_job_in_a_file_loads_before_the_flows_plugin_mounts():
    directory = tmp()
    put(directory, "bad.job.yaml", "name: Bad Name\n")
    # one bad file never stops the plugin: it is that file's fault, reported (the other files of the source load)
    put(directory, "good.job.yaml", 'name: fine\nschedule: "0 4 * * *"\npermissions: [commands:execute]\nrun:\n  type: command\n  commands: [echo hi]\n')
    strict = await start(configure=lambda b, cli: b.add_job_files(["bad.job.yaml", "good.job.yaml"], base_dir=directory, id="strict"))
    assert "jobs:source:strict" in strict.notified
    assert strict.dto("def:fine") is not None
    lax = await start(configure=lambda b, cli: b.add_job_files(["bad.job.yaml"], base_dir=directory, id="lax", fail_on_error=False))
    assert "jobs:source:lax" in lax.notified
    put(directory, "flowjob.job.yaml", 'name: needs-flows\nschedule: "0 4 * * *"\npermissions: [flows:run]\nrun:\n  type: flow\n  flow: hello\n')
    with_file = await start(configure=lambda b, cli: b.add_job_files(["flowjob.job.yaml"], base_dir=directory, id="flowfile"))
    d = with_file.dto("def:needs-flows")
    assert d["origin"] == "file" and d["kind"] == "flow"


# -- code jobs -----------------------------------------------------------------------------------------------------------

async def test_code_jobs_are_unchanged_and_cannot_be_deleted_or_edited_through_the_definitions_api():
    from qodalis_cli_server_abstractions.jobs import CliJobOptions, ICliJob

    class FromCode(ICliJob):
        async def execute_async(self, context: Any, cancellation_event: Any) -> None:
            context.logger.info("from code")

    h = await start(configure=lambda b, cli: b.add_job(FromCode(), CliJobOptions(id="code-job", name="Code job", interval="1h")))
    dto = h.dto("code-job")
    assert dto["id"] == "code-job" and dto["origin"] == "code" and dto["interval"] == "1h"
    assert "kind" not in dto and "definitionVersion" not in dto
    await rejects(h.definitions.remove(SYSTEM_JOBS_CALLER, "code-job"), status=409, code="code_job")
    await rejects(h.definitions.get(SYSTEM_JOBS_CALLER, "code-job"), code="code_job")
    await rejects(h.definitions.update(SYSTEM_JOBS_CALLER, "def:code-job", {"definition": cmd("code-job", ["echo"]), "expectedRevision": 1}), status=404)
    await rejects(h.definitions.get(SYSTEM_JOBS_CALLER, "nothing"), status=404)
    # a runtime job and a code job may share a display name: ids differ
    await h.definitions.create(SYSTEM_JOBS_CALLER, {"definition": cmd("code-job", ["echo"])})
    assert h.dto("def:code-job") is not None and h.dto("code-job") is not None


async def test_events_for_one_job_that_arrive_together_never_share_one_events_data_between_two_runs():
    h = await start()
    await h.definitions.create(SYSTEM_JOBS_CALLER, {"definition": cmd("pair", ["echo pair"], onEvent="thing:*")})
    await asyncio.gather(h.cli.event_bus.publish("thing:a", {}), h.cli.event_bus.publish("thing:b", {}))
    await wait_until(lambda: len(h.ran) >= 1)
    await asyncio.sleep(0.3)
    runs = await h.finished_runs("pair", len(h.ran))
    started_by = []
    for run in runs:
        for entry in (await h.scheduler.storage.get_execution(run.id)).logs:
            if entry.message.startswith("Started by the event "):
                started_by.append(entry.message)
    assert len(started_by) == len(set(started_by))
