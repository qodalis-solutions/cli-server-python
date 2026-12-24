"""Steps from plugins: the service flows.steps:<pluginId>, mount errors, plugins that come and go, any mount order, messaging.send and
jobs.trigger against the real messaging plugin and job scheduler."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from typing import Any

import pytest

from qodalis_cli_flows.errors import FlowsError
from qodalis_cli_flows.plugin_steps import PluginSteps, plugin_steps_from_services, step_name_problem
from qodalis_cli_flows.service import SYSTEM_CALLER
from qodalis_cli_flows.store import PageRequest
from qodalis_cli_jobs.cli_jobs_builder import CliJobsBuilder
from qodalis_cli_jobs.flow_steps import create_jobs_flow_steps
from qodalis_cli_messaging.flow_steps import create_messaging_flow_steps
from qodalis_cli_server_abstractions import CliCaller, CliJobOptions, FlowStepError, FlowStepPort, FlowStepType, ICliJob

from .flows_helpers import chain
from .messaging_helpers import FakeProvider, started
from .test_flows_steps import e2e, step_ctx


class Services:
    """A plugin service registry (get, set, has) as the server's."""

    def __init__(self) -> None:
        self.values: dict[str, Any] = {}

    def get(self, name):
        return self.values.get(name)

    def set(self, name, value):
        if value is None:
            self.values.pop(name, None)
        else:
            self.values[name] = value

    def has(self, name):
        return name in self.values

    def names(self, prefix=""):
        return [n for n in self.values if n.startswith(prefix)]


def echo(**over) -> FlowStepType:
    async def execute(ctx):
        return FlowStepPort(port="out", output={"said": f"echo {ctx.config.get('text')}"})

    fields = dict(type="acme.echo", title="Echo", group="acme", ports=["out"],
                  config_schema={"type": "object", "properties": {"text": {"type": "string", "title": "Text", "description": "What to echo"}}, "required": ["text"]},
                  output_schema={"type": "object", "properties": {"said": {"type": "string"}}}, execute=execute)
    fields.update(over)
    return FlowStepType(**fields)


class Mounted:
    """An e2e flows server whose registry reads the plugin steps from ``services``."""

    pass


async def start(services: Services | None = None, host_steps: list | None = None):
    services = services or Services()
    holder: dict = {}

    def register(registry):
        for step in host_steps or []:
            registry.register(step, "host")
        holder["steps"] = PluginSteps(registry, plugin_steps_from_services(services))
        holder["steps"].collect(True)

    e = await e2e(register=register)
    e.services, e.plugin_steps = services, holder["steps"]

    async def changed():
        e.plugin_steps.plugins_changed()

    e.changed = changed

    async def make(name, definition, publish=True):
        await e.service.create(SYSTEM_CALLER, {"name": name, "definition": definition})
        if publish:
            await e.service.publish(SYSTEM_CALLER, name)

    async def run(name, run_input=None, timeout_ms=15_000):
        return await e.service.wait_for_run(SYSTEM_CALLER, (await e.service.start_run(name, {"input": run_input}))["runId"], timeout_ms, poll_ms=10)

    e.make, e.run = make, run
    return e


def steps(*items):
    return [{"id": i[0], "type": i[1], "config": i[2]} for i in items]


def flow_chain(items, permissions=None):
    definition = chain([(i[0], i[1], i[2]) for i in items])
    # chain() ends at the last step; add the end node like the Node helper
    last = items[-1][0]
    definition["nodes"].append({"id": "done", "type": "control.end", "config": {}})
    definition["edges"].append({"id": f"e{len(items) + 1}", "from": last, "to": "done", "port": "out"})
    if permissions:
        definition["permissions"] = permissions
    return definition


# -- plugin steps --------------------------------------------------------------------------------------------------------

async def test_a_step_shared_as_flows_steps_plugin_appears_in_the_catalog_with_its_schema_and_ports_and_changes_the_signature():
    e = await start()
    before = e.registry.signature()
    assert not any(s["type"] == "acme.echo" for s in e.registry.catalog())
    e.services.set("flows.steps:acme", [echo()])
    await e.changed()
    entry = next(s for s in e.registry.catalog() if s["type"] == "acme.echo")
    assert (entry["plugin"], entry["group"], entry["ports"], entry["available"]) == ("acme", "acme", ["out"], True)
    assert entry["configSchema"]["required"] == ["text"]
    assert entry["configSchema"]["properties"]["text"]["title"] == "Text" and entry["configSchema"]["properties"]["text"]["description"] == "What to echo"
    assert e.registry.signature() != before
    await e.stop()


@pytest.mark.parametrize("step_type,why", [("other.thing", r"must start with acme\."), ("action.thing", "reserved prefix"), ("control.thing", "reserved prefix"),
                                           ("acme.Bad-name", "invalid name"), ("nodot", r"<prefix>\.<name>")])
def test_a_type_without_the_plugin_prefix_with_a_reserved_prefix_or_with_a_bad_name_is_refused_at_mount_naming_the_plugin(step_type, why):
    from qodalis_cli_flows.steps.registry import FlowStepRegistry, register_built_in_steps

    services = Services()
    services.set("flows.steps:acme", [echo(type=step_type)])
    registry = FlowStepRegistry()
    register_built_in_steps(registry)
    with pytest.raises(ValueError, match="acme") as info:
        PluginSteps(registry, plugin_steps_from_services(services)).collect(True)
    assert __import__("re").search(why, str(info.value))
    assert step_name_problem(step_type, "acme")


async def test_a_wrong_name_after_mount_is_logged_and_left_out_not_raised():
    e = await start()
    e.services.set("flows.steps:acme", [echo(type="other.thing"), echo()])
    await e.changed()
    assert e.registry.has("acme.echo") and not e.registry.has("other.thing")
    await e.stop()


async def test_a_flow_using_a_plugin_step_runs_it_and_exposes_its_output_to_the_next_step_a_function_valued_service_works_a_host_step_too():
    services = Services()
    services.set("flows.steps:acme", lambda: [echo()])
    e = await start(services, [echo(type="host.echo", title="Host echo")])
    await e.make("chain", flow_chain([("say", "acme.echo", {"text": "hi {{ trigger.input.who }}"}), ("host", "host.echo", {"text": "{{ steps.say.output.said }}"}),
                                      ("keep", "control.set", {"values": {"heard": "{{ steps.host.output.said }}"}})]))
    done = await e.run("chain", {"who": "Ana"})
    assert done["status"] == "completed" and done["state"]["vars"]["heard"] == "echo echo hi Ana"
    await e.stop()


async def test_a_step_added_after_plugins_changed_appears_without_a_restart():
    e = await start()
    assert not e.registry.has("late.step")
    e.services.set("flows.steps:late", [echo(type="late.step")])
    await e.changed()
    assert e.registry.is_available("late.step")
    await e.stop()


async def test_a_flow_whose_plugin_step_is_gone_cannot_be_published_and_a_run_in_flight_fails_the_step_with_step_unavailable():
    services = Services()
    services.set("flows.steps:acme", [echo()])
    e = await start(services)
    await e.make("waits", {"schema": 1, "nodes": steps(("trigger", "trigger.manual", {}), ("pause", "control.wait", {"duration": "1s"}), ("say", "acme.echo", {"text": "x"})),
                           "edges": [{"id": "e1", "from": "trigger", "to": "pause", "port": "out"}, {"id": "e2", "from": "pause", "to": "say", "port": "out"}]})
    await e.make("later", flow_chain([("say", "acme.echo", {"text": "x"})]), False)
    started_run = (await e.service.start_run("waits", {}))["runId"]

    async def waiting():
        run = await e.store.get_run(started_run)
        return run if run["status"] == "waiting" else None

    await e.wait_for(waiting)
    services.set("flows.steps:acme", None)
    await e.changed()
    entry = next(s for s in e.registry.catalog() if s["type"] == "acme.echo")
    assert entry["available"] is False and entry["unavailableReason"] == "the plugin acme is not installed"
    with pytest.raises(FlowsError) as info:
        await e.service.publish(SYSTEM_CALLER, "later")
    issues = info.value.details["issues"]
    assert info.value.code == "invalid_definition" and any(i["code"] == "unknown_type" and i["nodeId"] == "say" for i in issues)
    e.skew["ms"] += 2000  # the wait (1 s) ends on the engine's clock
    e.worker.wake()
    run = await e.finished(started_run)
    assert run["status"] == "failed" and run["error"]["code"] == "step_unavailable" and run["error"]["nodeId"] == "say"
    assert "the plugin acme is not installed" in run["error"]["message"]
    # it comes back with the plugin
    services.set("flows.steps:acme", [echo()])
    await e.changed()
    assert e.registry.is_available("acme.echo")
    await e.stop()


async def test_an_inline_plugin_step_costs_no_extra_transaction():
    async def count(inline: bool) -> int:
        services = Services()
        services.set("flows.steps:acme", [echo(inline=True) if inline else echo()])
        e = await start(services)
        saves = {"n": 0}
        real = e.store.save_run

        async def counted(*args, **kwargs):
            saves["n"] += 1
            return await real(*args, **kwargs)

        e.store.save_run = counted
        await e.make("one", flow_chain([("say", "acme.echo", {"text": "x"})]))
        assert (await e.run("one"))["status"] == "completed"
        await e.stop()
        return saves["n"]

    inline_saves = await count(True)
    plain_saves = await count(False)
    assert inline_saves == 1 and plain_saves > inline_saves


# -- any mount order -----------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("order", [("jobs", "messaging", "flows"), ("flows", "jobs", "messaging"), ("messaging", "flows", "jobs")])
async def test_a_host_mounting_in_any_order_lists_jobs_trigger_and_messaging_send_and_a_flow_starts_a_real_job(order):
    services = Services()
    ran: list[str] = []

    class Nightly(ICliJob):
        async def execute_async(self, context, cancellation_event):
            ran.append("nightly")

    class Broken(ICliJob):
        async def execute_async(self, context, cancellation_event):
            ran.append("broken")
            raise RuntimeError("the export failed")

    jobs = CliJobsBuilder().build()
    jobs.scheduler.register(Nightly(), CliJobOptions(id="nightly", name="Nightly", interval="1h", max_retries=0))
    jobs.scheduler.register(Broken(), CliJobOptions(id="broken", name="Broken", interval="1h", max_retries=0))
    messaging = await started("memory", None, FakeProvider("fake", ("email",)))
    holder: dict = {}

    def register(registry):
        from qodalis_cli_flows.steps.registry import FlowStepRegistry  # noqa: F401

        holder["steps"] = PluginSteps(registry, lambda: [])

    e = await e2e(register=register)
    mounted: list[Any] = []

    def mount(name):
        if name == "jobs":
            services.set("flows.steps:jobs", create_jobs_flow_steps(jobs.scheduler))
        elif name == "messaging":
            services.set("flows.steps:messaging", create_messaging_flow_steps(messaging.service))
        else:
            holder["steps"].use_services(services)
            mounted.append(holder["steps"])
            return
        # The plugins mounted earlier re-read what the others share, whatever the order
        for other in mounted:
            other.plugins_changed()

    for name in order:
        mount(name)
    await jobs.scheduler.start()

    catalog = {s["type"]: s for s in e.registry.catalog()}
    job = catalog["jobs.trigger"]
    assert (job["group"], job["title"], job["available"], job["requiredPermissions"]) == ("Jobs", "Trigger a job", True, ["jobs:manage"])
    assert job["icon"] and job["description"]
    assert job["configSchema"]["properties"]["job"]["format"] == "job" and job["configSchema"]["properties"]["job"]["type"] == "string"
    assert job["configSchema"]["properties"]["wait"]["type"] == "boolean" and job["configSchema"]["properties"]["wait"]["default"] is False
    assert job["configSchema"]["required"] == ["job"]
    msg = catalog["messaging.send"]
    assert (msg["group"], msg["title"], msg["available"]) == ("Messaging", "Send a message", True)
    assert "demo.nothing" not in catalog

    def trigger_flow(job_name, wait):
        definition = flow_chain([("run", "jobs.trigger", {"job": job_name, "wait": wait})], ["jobs:manage"])
        definition["nodes"][-1]["config"] = {"output": {"runId": "{{ steps.run.output.runId }}", "status": '{{ coalesce(steps.run.output.status, "started") }}'}}
        return definition

    async def run_flow(name, definition):
        await e.service.create(SYSTEM_CALLER, {"name": name, "definition": definition})
        await e.service.publish(SYSTEM_CALLER, name)
        return await e.service.wait_for_run(SYSTEM_CALLER, (await e.service.start_run(name, {}))["runId"], 15_000, poll_ms=10)

    started_run = await run_flow("start-nightly", trigger_flow("nightly", False))
    assert started_run["status"] == "completed"
    for _ in range(200):
        if "nightly" in ran:
            break
        await asyncio.sleep(0.01)
    assert "nightly" in ran
    waited = await run_flow("wait-nightly", trigger_flow("Nightly", True))
    assert waited["status"] == "completed" and waited["output"]["status"] == "completed"
    assert ran.count("nightly") == 2
    failed = await run_flow("wait-broken", trigger_flow("broken", True))
    assert failed["status"] == "failed" and failed["error"]["code"] == "step_error" and "Broken failed" in failed["error"]["message"]
    # The step's own output stays readable on the error branch
    rows = (await e.service.steps(SYSTEM_CALLER, failed["id"], {}))["items"]
    assert next(r for r in rows if r["nodeId"] == "run")["output"]["status"] == "failed"
    await e.stop()
    await jobs.scheduler.stop()
    await messaging.dispose() if hasattr(messaging, "dispose") else None


# -- messaging.send ------------------------------------------------------------------------------------------------------

async def test_messaging_send_queues_a_message_through_the_real_messaging_plugin_output_message_id():
    provider = FakeProvider("fake", ("email",))
    messaging = await started("memory", None, provider)
    services = Services()
    services.set("flows.steps:messaging", create_messaging_flow_steps(messaging.service))
    e = await start(services)
    definition = flow_chain([("mail", "messaging.send", {"channel": "email", "to": "{{ trigger.input.to }}", "subject": "Hello {{ trigger.input.name }}", "body": "line one\nline two"}),
                             ("keep", "control.set", {"values": {"id": "{{ steps.mail.output.messageId }}"}})], ["messaging:send"])
    await e.make("tell", definition)
    done = await e.run("tell", {"to": "ana@example.com", "name": "Ana"})
    assert done["status"] == "completed"
    message_id = done["state"]["vars"]["id"]
    await messaging.service.tick()
    assert len(provider.sent) == 1
    assert provider.sent[0].subject == "Hello Ana" and provider.sent[0].text == "line one\nline two" and list(provider.sent[0].to) == ["ana@example.com"]
    assert isinstance(message_id, str) and message_id
    await e.stop()


async def test_messaging_send_fails_with_permission_denied_when_the_flow_does_not_grant_it_a_messaging_error_is_config_error():
    messaging = await started("memory", None, FakeProvider("fake", ("email",)))
    services = Services()
    services.set("flows.steps:messaging", create_messaging_flow_steps(messaging.service))
    e = await start(services)
    await e.make("nogrant", flow_chain([("mail", "messaging.send", {"channel": "email", "to": "a@example.com", "subject": "s", "body": "b"})]), False)
    draft = await e.service.wait_for_run(SYSTEM_CALLER, (await e.service.start_run("nogrant", {"version": "draft"}))["runId"], 15_000, poll_ms=10)
    assert draft["status"] == "failed" and draft["error"]["code"] == "permission_denied" and draft["error"]["nodeId"] == "mail"
    await e.make("badto", flow_chain([("mail", "messaging.send", {"channel": "email", "to": "nope", "subject": "s", "body": "b"})], ["messaging:send"]))
    bad = await e.run("badto")
    assert bad["status"] == "failed" and bad["error"]["code"] == "config_error"
    await e.stop()


async def test_the_idempotency_key_reaches_messaging_the_same_step_key_sends_once():
    provider = FakeProvider("fake", ("email",))
    messaging = await started("memory", None, provider)
    step = create_messaging_flow_steps(messaging.service)[0]
    ctx = step_ctx({"channel": "email", "to": "a@example.com", "subject": "s", "body": "b"}, ["messaging:send"], flow_name="tell")
    first = await step.execute(ctx)
    again = await step.execute(ctx)
    assert again.output["messageId"] == first.output["messageId"]
    await messaging.service.tick()
    assert len(provider.sent) == 1
    refused_ctx = step_ctx({"channel": "email", "to": "a@example.com", "subject": "s", "body": "b"}, [], flow_name="u")
    refused_ctx.idempotency_key = "other"
    with pytest.raises(Exception) as info:
        await step.execute(refused_ctx)
    assert isinstance(info.value, FlowStepError)


# -- jobs.trigger --------------------------------------------------------------------------------------------------------

async def test_jobs_trigger_starts_the_job_and_returns_its_run_id_by_id_or_name_unknown_is_config_error_permission_denied_without_jobs_manage():
    ran: list[str] = []

    class Nightly(ICliJob):
        async def execute_async(self, context, cancellation_event):
            ran.append("nightly")

    jobs = CliJobsBuilder().build()
    jobs.scheduler.register(Nightly(), CliJobOptions(id="nightly", name="Nightly job", interval="1h", max_retries=0))
    await jobs.scheduler.start()
    services = Services()
    services.set("flows.steps:jobs", create_jobs_flow_steps(jobs.scheduler))
    e = await start(services)
    await e.make("kick", flow_chain([("go", "jobs.trigger", {"job": "nightly"})], ["jobs:manage"]))
    done = await e.run("kick")
    assert done["status"] == "completed"
    rows = (await e.service.steps(SYSTEM_CALLER, done["id"], {}))["items"]
    run_id = next(r for r in rows if r["nodeId"] == "go")["output"]["runId"]
    assert isinstance(run_id, str)
    items, _ = await jobs.scheduler.query_executions(__import__("qodalis_cli_server_abstractions").JobExecutionQuery(job_ids=["nightly"], limit=5))
    assert run_id in [x.id for x in items]
    await e.make("byname", flow_chain([("go", "jobs.trigger", {"job": "Nightly job"})], ["jobs:manage"]))
    assert (await e.run("byname"))["status"] == "completed"
    await e.make("ghost", flow_chain([("go", "jobs.trigger", {"job": "nope"})], ["jobs:manage"]))
    ghost = await e.run("ghost")
    assert ghost["error"]["code"] == "config_error" and ghost["error"]["nodeId"] == "go"
    await e.make("nogrant", flow_chain([("go", "jobs.trigger", {"job": "nightly"})]), False)
    denied = await e.service.wait_for_run(SYSTEM_CALLER, (await e.service.start_run("nogrant", {"version": "draft"}))["runId"], 15_000, poll_ms=10)
    assert denied["error"]["code"] == "permission_denied"
    await e.stop()
    await jobs.scheduler.stop()


def test_the_real_plugin_services_list_shared_names_by_prefix():
    from qodalis_cli.server_plugins.cli_server_plugins import CliPluginServices

    services = CliPluginServices()
    services.set("flows.steps:acme", [])
    services.set("flows.steps:jobs", [])
    services.set("users", object())
    assert sorted(services.names("flows.steps:")) == ["flows.steps:acme", "flows.steps:jobs"]
    assert "users" in services.names()
