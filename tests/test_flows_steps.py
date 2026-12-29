"""The built-in action steps and the flows working end to end on the memory store with the real worker, triggers, service and steps."""

from __future__ import annotations

from types import SimpleNamespace

import asyncio
import functools
import json
import threading
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import pytest

from qodalis_server import QdServerOptions, create_qd_server
from qodalis_server.services import get_qd_caller
from qodalis_server.services.qd_event_bus import QdEventBus
from qodalis_server_flows.compile import CompiledCache
from qodalis_server_flows.engine import FlowEngine
from qodalis_server_flows.errors import FlowsError
from qodalis_server_flows.memory_store import MemoryFlowsStore
from qodalis_server_flows.service import SYSTEM_CALLER, FlowsService
from qodalis_server_flows.steps.command import create_command_step
from qodalis_server_flows.steps.http import create_http_step
from qodalis_server_flows.steps.notify import create_notify_step
from qodalis_server_flows.steps.publish_event import create_publish_event_step
from qodalis_server_flows.steps.registry import BuiltInStepDeps, FlowStepRegistry, register_built_in_steps
from qodalis_server_flows.store import PageRequest
from qodalis_server_flows.triggers import FlowTriggers
from qodalis_server_flows.worker import FlowWorker
from qodalis_server_abstractions import (
    COMMANDS_EXECUTOR_SERVICE,
    QdCaller,
    CliCommandProcessor,
    CliProcessCommand,
    FlowContext,
    FlowStepContext,
    FlowStepError,
    guarded_fetch,
)
from qodalis_server_abstractions.events import QdEventPublishOptions


def Proc(command: str, handler=None, **attrs: Any) -> CliCommandProcessor:  # noqa: N802
    async def handle_async(self, cmd: CliProcessCommand, cancellation_event: asyncio.Event | None = None) -> str:
        return handler(cmd) if handler is not None else f"{command} ok"

    return type(f"Proc_{command}", (CliCommandProcessor,), {"command": command, "description": command, "handle_async": handle_async, **attrs})()


def command_server():
    ran: list[str] = []

    def echo(c):
        ran.append(f"echo {c.value or ''}")
        return str(c.value or "")

    def who(c):
        ran.append("who")
        caller = get_qd_caller()
        return caller.user_id if caller else "nobody"

    def secret(c):
        ran.append("secret")
        return "the secret"

    def boom(c):
        ran.append("boom")
        raise RuntimeError("it broke: " + "x" * 3000)

    def configure(b):
        b.add_processor(Proc("echo", echo, value_required=False, accepts_value=True))
        b.add_processor(Proc("who", who))
        b.add_processor(Proc("secret", secret, required_permissions=["secret:read"]))
        b.add_processor(Proc("boom", boom))

    cli = create_qd_server(QdServerOptions(configure=configure))
    return cli.builder.plugin_services.get(COMMANDS_EXECUTOR_SERVICE), ran


def step_ctx(config: dict, permissions=None, trigger=None, correlation_id="corr-1", hops=0, flow_name="my-flow", timeout_ms=None, run_id="run-1") -> FlowStepContext:
    return FlowStepContext(
        config=config,
        context=FlowContext(trigger=trigger or {"kind": "manual", "input": {}, "data": {}}, steps={}, vars={}, run={"id": run_id, "correlationId": correlation_id, "hops": hops},
                            flow={"id": "flow-1", "name": flow_name, "version": 1}),
        idempotency_key="run-1:n:1", cancellation_event=asyncio.Event(), timeout_ms=timeout_ms,
        caller=QdCaller(user_id=f"flow:{flow_name}", user_name=f"flow:{flow_name}", permissions=permissions or []), logger=None,
        now=lambda: datetime(2026, 12, 24, 10, tzinfo=timezone.utc), flow={"id": "flow-1", "name": flow_name, "version": 1}, run_id=run_id, node_id="n")


async def fails(awaitable) -> FlowStepError:
    with pytest.raises(FlowStepError) as info:
        await awaitable
    return info.value


# -- action.command ------------------------------------------------------------------------------------------------------

async def test_command_returns_exit_code_outputs_and_text():
    executor, _ = command_server()
    result = await create_command_step(executor)(step_ctx({"command": "echo hello"}, ["commands:execute"]))
    assert result.port == "out" and result.output["exitCode"] == 0 and result.output["text"] == "hello"
    assert isinstance(result.output["outputs"], list)


async def test_command_fails_with_permission_denied_when_the_flow_lacks_the_permission_and_the_command_does_not_run():
    executor, ran = command_server()
    step = create_command_step(executor)
    err = await fails(step(step_ctx({"command": "secret"}, ["commands:execute"])))
    assert err.code == "permission_denied" and "secret:read" in err.message
    none = await fails(step(step_ctx({"command": "echo x"}, [])))
    assert none.code == "permission_denied" and "commands:execute" in none.message
    assert ran == []
    assert (await step(step_ctx({"command": "secret"}, ["commands:execute", "secret:*"]))).output["text"] == "the secret"


async def test_a_non_zero_exit_is_command_failed_with_the_text_first_2000_characters_and_keeps_the_output():
    executor, _ = command_server()
    err = await fails(create_command_step(executor)(step_ctx({"command": "boom"}, ["commands:execute"])))
    assert err.code == "command_failed" and len(err.message) == 2000 and "it broke" in err.message
    assert err.output["exitCode"] == 1 and len(err.output["text"]) > 2000


async def test_an_unknown_command_is_command_failed_too():
    executor, _ = command_server()
    assert (await fails(create_command_step(executor)(step_ctx({"command": "nonesuch"}, ["commands:execute"])))).code == "command_failed"


async def test_the_command_sees_the_flow_as_its_caller():
    executor, _ = command_server()
    result = await create_command_step(executor)(step_ctx({"command": "who"}, ["commands:execute"], flow_name="nightly"))
    assert result.output["text"] == "flow:nightly"


# -- action.http ---------------------------------------------------------------------------------------------------------

class _Handler(BaseHTTPRequestHandler):
    seen: dict = {}

    def log_message(self, *args):  # noqa: D401
        return None

    def _handle(self):
        length = int(self.headers.get("content-length") or 0)
        body = self.rfile.read(length).decode() if length else ""
        type(self).seen = {"method": self.command, "url": self.path, "headers": {k.lower(): v for k, v in self.headers.items()}, "body": body}
        path = self.path
        if path == "/json":
            self._send(200, json.dumps({"kind": "ok", "n": 1}), "application/json")
        elif path == "/slow":
            threading.Event().wait(0.4)
            try:
                self._send(200, "late", "text/plain")
            except OSError:
                pass
        elif path == "/big":
            self._send(200, "x" * (300 * 1024), "text/plain")
        elif path == "/fail":
            self._send(500, json.dumps({"error": "down"}), "application/json")
        elif path == "/warn":
            self._send(200, json.dumps({"level": "warn"}), "application/json")
        elif path == "/down":
            self._send(503, "down", "text/plain")
        else:
            self._send(404, "no", "text/plain")

    def _send(self, status, text, content_type):
        data = text.encode()
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    do_GET = do_POST = do_PUT = _handle  # noqa: N815


@pytest.fixture(scope="module")
def server():
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    yield srv
    srv.shutdown()
    srv.server_close()
    thread.join(timeout=5)


def base_of(srv) -> str:
    return f"http://127.0.0.1:{srv.server_address[1]}"


local = functools.partial(guarded_fetch, allow_private=True)


def http_step(allowed=None, fetch=local):
    return create_http_step(lambda: allowed or [], fetch)


async def test_http_refuses_a_private_address_through_the_real_guard_and_a_host_outside_http_allowed_hosts(server):
    base = base_of(server)
    real = create_http_step(lambda: [])
    for url in (f"{base}/json", "http://169.254.169.254/latest", "file:///etc/passwd"):
        assert (await fails(real(step_ctx({"url": url})))).code == "http_blocked", url
    err = await fails(http_step(["api.example.com"])(step_ctx({"url": f"{base}/json"})))
    assert err.code == "http_blocked" and "not allowed" in err.message
    assert (await fails(http_step(["*.example.com"])(step_ctx({"url": "https://example.com/"})))).code == "http_blocked"


async def test_http_sends_the_method_headers_the_idempotency_key_and_a_json_body(server):
    result = await http_step()(step_ctx({"method": "post", "url": f"{base_of(server)}/json", "headers": {"X-One": "a", "X-Num": 5}, "body": {"a": [1, 2]}}))
    seen = _Handler.seen
    assert (seen["method"], seen["body"]) == ("POST", '{"a":[1,2]}')
    assert seen["headers"]["idempotency-key"] == "run-1:n:1" and seen["headers"]["content-type"] == "application/json"
    assert seen["headers"]["x-one"] == "a" and seen["headers"]["x-num"] == "5"
    assert result.port == "out" and result.output["status"] == 200 and result.output["body"] == {"kind": "ok", "n": 1}


async def test_http_sends_a_text_body_as_it_is_and_no_body_for_null(server):
    base = base_of(server)
    await http_step()(step_ctx({"method": "PUT", "url": f"{base}/json", "body": "plain text"}))
    assert (_Handler.seen["method"], _Handler.seen["body"]) == ("PUT", "plain text")
    await http_step()(step_ctx({"method": "POST", "url": f"{base}/json", "body": None}))
    assert _Handler.seen["body"] == ""


async def test_http_parses_a_json_answer_and_fails_on_a_status_outside_expect_status_keeping_the_answer_as_the_error_output(server):
    base = base_of(server)
    ok = await http_step()(step_ctx({"url": f"{base}/json"}))
    assert "json" in ok.output["headers"]["content-type"]
    err = await fails(http_step()(step_ctx({"url": f"{base}/fail"})))
    assert (err.code, err.message) == ("http_status", "HTTP 500") and err.output["status"] == 500 and err.output["body"] == {"error": "down"}
    assert (await http_step()(step_ctx({"url": f"{base}/fail", "expectStatus": ["5xx"]}))).output["status"] == 500
    assert (await http_step()(step_ctx({"url": f"{base}/nope", "expectStatus": [404]}))).output["status"] == 404


async def test_http_marks_a_long_answer_truncated(server):
    result = await http_step()(step_ctx({"url": f"{base_of(server)}/big"}))
    assert result.output["truncated"] is True and len(result.output["body"]) <= 256 * 1024


async def test_http_the_policy_timeout_of_the_node_reaches_the_call(server):
    base = base_of(server)
    err = await fails(http_step()(step_ctx({"url": f"{base}/slow"}, timeout_ms=50)))
    assert err.code == "http_error" and "timed out" in err.message
    assert (await http_step()(step_ctx({"url": f"{base}/slow"}, timeout_ms=5000))).output["body"] == "late"


async def test_http_a_network_failure_is_http_error(server):
    # a local port nobody listens on: bound once to get a free number, then closed, so the connection is refused on this machine only
    import socket

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    dead = f"http://127.0.0.1:{port}/"
    assert (await fails(http_step()(step_ctx({"url": dead})))).code == "http_error"


# -- action.publishEvent -------------------------------------------------------------------------------------------------

def publish_setup(declared=None):
    bus = QdEventBus()
    seen: list[Any] = []
    bus.subscribe("*", lambda e: seen.append(e))
    declared = declared or {}
    return seen, create_publish_event_step(bus, lambda t: declared.get(t))


async def test_an_event_the_bus_would_refuse_data_over_256_kb_fails_the_step_with_invalid_event_and_the_time_is_the_servers():
    seen, step = publish_setup()
    err = await fails(step(step_ctx({"event": "a:big", "data": {"blob": "x" * (300 * 1024)}})))
    assert err.code == "invalid_event" and "256 KB" in str(err) and seen == []
    await step(step_ctx({"event": "a:timed", "data": {"timestamp": "1999-01-01T00:00:00Z"}}))
    assert seen[0].timestamp.startswith("20") and seen[0].timestamp != "1999-01-01T00:00:00Z"


async def test_publish_event_publishes_with_source_flows_the_correlation_of_the_run_and_hops_plus_one_the_cause_is_the_trigger_event():
    seen, step = publish_setup()
    result = await step(step_ctx({"event": "shop:checked", "data": {"id": 7}}, correlation_id="chain-9", hops=2, trigger={"kind": "event", "event": "shop:order", "id": "ev-1", "data": {}}))
    assert len(seen) == 1
    e = seen[0]
    assert (e.type, e.source, e.correlation_id, e.causation_id, e.hops, e.data) == ("shop:checked", "flows", "chain-9", "ev-1", 3, {"id": 7})
    assert e.audience.permission is None
    assert result.port == "out" and result.output == {"id": e.id}


async def test_publish_event_delay_seconds_becomes_not_before_and_a_refusal_fails_the_step_with_its_code():
    seen, step = publish_setup()
    result = await step(step_ctx({"event": "shop:later", "data": {"id": 1}, "delaySeconds": 600}))
    assert seen == [] and result.port == "out" and result.output["notBefore"].endswith("Z") and "id" in result.output
    err = await fails(step(step_ctx({"event": "shop:later", "delaySeconds": 8 * 86400})))
    assert err.code == "config_error"
    err = await fails(step(step_ctx({"event": "shop:later", "delaySeconds": "soon"})))
    assert err.code == "config_error"


async def test_publish_event_has_no_cause_for_a_manual_or_schedule_run_and_defaults_data():
    seen, step = publish_setup()
    await step(step_ctx({"event": "a:b"}))
    await step(step_ctx({"event": "a:b"}, trigger={"kind": "schedule", "scheduledAt": "x"}))
    assert [e.causation_id for e in seen] == [None, None]
    assert seen[0].data == {} and seen[0].hops == 1


async def test_publish_event_leaves_the_audience_to_the_declaration_and_refuses_a_type_that_is_not_publishable():
    seen, step = publish_setup({"demo:done": SimpleNamespace(publishable=True), "demo:mine": SimpleNamespace(publishable=False)})
    await step(step_ctx({"event": "demo:done"}))
    assert seen[0].audience.permission is None
    assert (await fails(step(step_ctx({"event": "demo:mine"})))).code == "config_error"


async def test_publish_event_refuses_a_type_that_is_not_namespace_name_with_config_error_and_publishes_nothing():
    seen, step = publish_setup()
    for event in ("nocolon", ":x", "a b:c", ""):
        assert (await fails(step(step_ctx({"event": event})))).code == "config_error"
    assert seen == []


# -- action.notify -------------------------------------------------------------------------------------------------------

class FakeNotifications:
    def __init__(self):
        self.by_key: dict = {}
        self.calls: list = []

    def notify(self, n):
        self.calls.append(n)
        self.by_key[n["key"]] = n
        return n


async def test_notify_creates_the_notification_with_the_key_flows_flow_node_and_the_run_in_its_data_and_a_second_run_updates_the_same_key():
    n = FakeNotifications()
    step = create_notify_step(lambda: n)
    first = await step(step_ctx({"title": "T", "message": "M", "link": "/x", "requiredPermission": "jobs:read", "severity": "warning"}))
    assert first.output == {"key": "flows:flow-1:n"}
    assert n.calls[0] == {"key": "flows:flow-1:n", "kind": "flows.notify", "severity": "warning", "title": "T", "message": "M", "link": "/x", "requiredPermission": "jobs:read",
                          "data": {"flowId": "flow-1", "flowName": "my-flow", "runId": "run-1", "nodeId": "n"}}
    await step(step_ctx({"title": "T2", "message": "M2"}, run_id="run-2"))
    assert len(n.by_key) == 1
    got = n.by_key["flows:flow-1:n"]
    assert got["title"] == "T2" and got["severity"] == "info" and got["data"]["runId"] == "run-2" and "link" not in got


async def test_notify_a_refusal_of_the_notifications_service_is_step_error_without_a_service_it_is_step_unavailable():
    class Bad:
        def notify(self, n):
            raise ValueError("title is too long")

    err = await fails(create_notify_step(lambda: Bad())(step_ctx({"title": "T", "message": "M"})))
    assert (err.code, err.message) == ("step_error", "title is too long")
    assert (await fails(create_notify_step(lambda: None)(step_ctx({"title": "T", "message": "M"})))).code == "step_unavailable"


# -- registering with dependencies ---------------------------------------------------------------------------------------

def test_attaches_an_executor_where_the_dependency_is_there_and_marks_the_other_types_unavailable_with_the_reason():
    executor, _ = command_server()
    registry = FlowStepRegistry()
    register_built_in_steps(registry, deps=BuiltInStepDeps(executor=executor))
    catalog = {e["type"]: e for e in registry.catalog()}
    assert callable(registry.get("action.command").execute) and catalog["action.command"]["available"] is True
    for step_type in ("action.http", "action.publishEvent", "action.notify"):
        assert catalog[step_type]["available"] is False and catalog[step_type].get("unavailableReason"), step_type
        assert registry.is_available(step_type) is False
    assert catalog["control.set"]["available"] is True and "unavailableReason" not in catalog["control.set"]


def test_the_notify_type_follows_the_notifications_service_as_it_comes_and_goes():
    holder: dict = {"service": None}
    registry = FlowStepRegistry()
    register_built_in_steps(registry, deps=BuiltInStepDeps(notifications=lambda: holder["service"]))
    assert registry.is_available("action.notify") is False
    assert "notifications" in next(e for e in registry.catalog() if e["type"] == "action.notify")["unavailableReason"]
    holder["service"] = FakeNotifications()
    assert registry.is_available("action.notify") is True


def test_a_registry_without_dependencies_keeps_the_action_types_as_available_metadata():
    registry = FlowStepRegistry()
    register_built_in_steps(registry)
    assert registry.is_available("action.http") is True and registry.get("action.http").execute is None


async def test_publishing_a_flow_that_uses_an_unavailable_type_answers_invalid_definition():
    registry = FlowStepRegistry()
    register_built_in_steps(registry, deps=BuiltInStepDeps())
    service = FlowsService(MemoryFlowsStore(), registry, QdEventBus(), type("P", (), {"has": lambda self, n: True})())
    definition = {"schema": 1, "nodes": [{"id": "trigger", "type": "trigger.manual", "config": {}}, {"id": "n", "type": "action.notify", "config": {"title": "T", "message": "M"}}],
                  "edges": [{"id": "e1", "from": "trigger", "to": "n", "port": "out"}]}
    flow = await service.create(SYSTEM_CALLER, {"name": "x", "definition": definition})
    with pytest.raises(FlowsError) as info:
        await service.publish(SYSTEM_CALLER, flow["id"])
    assert info.value.code == "invalid_definition"


# -- end to end ----------------------------------------------------------------------------------------------------------

class FakeScheduler:
    def __init__(self):
        self.jobs: dict = {}

    def register(self, job, options):
        self.jobs[options.id] = job
        return options.id

    async def unregister(self, job_id):
        return self.jobs.pop(job_id, None) is not None

    async def update_options(self, job_id, **changes):
        return None

    async def fire(self, flow_id: str) -> dict:
        for _ in range(200):  # the job appears when the triggers have synced after the publish
            if f"flows:{flow_id}" in self.jobs:
                break
            await asyncio.sleep(0.005)
        props: dict = {}

        class Ctx:
            properties = props

            class logger:  # noqa: N801
                @staticmethod
                def info(message):  # noqa: ARG004
                    return None

        await self.jobs[f"flows:{flow_id}"].execute_async(Ctx, asyncio.Event())
        return props


KINDS = ("memory", "sqlite")
FINISHED = ("completed", "failed", "cancelled", "timed_out")


async def make_store(kind: str):
    """``(store, close)``: the memory store, or the SQL store on a SQLite database in memory."""
    if kind == "memory":
        return MemoryFlowsStore(), lambda: None
    import sqlite3

    from qodalis_server_databases import sqlite_connection
    from qodalis_server_flows.sql_store import SqlFlowsStore

    db = sqlite3.connect(":memory:", check_same_thread=False)
    sql = SqlFlowsStore(sqlite_connection(db))
    await sql.ready()
    return sql, db.close


async def e2e(fetch=None, store=None, register=None, kind="memory", interval=20, parallel=10):
    executor, ran = command_server()
    close_store = lambda: None  # noqa: E731
    if store is None:
        store, close_store = await make_store(kind)
    bus = QdEventBus()
    events: list[Any] = []
    bus.subscribe("*", lambda e: events.append(e))
    notes = FakeNotifications()
    registry = FlowStepRegistry()
    register_built_in_steps(registry, deps=BuiltInStepDeps(executor=executor, http={"fetch": fetch, "allowed_hosts": lambda: []}, event_bus=bus, catalog=lambda t: None, notifications=lambda: notes))
    if register:
        register(registry)
    compiled = CompiledCache(registry)
    audits: list[dict] = []
    scheduler = FakeScheduler()
    skew = {"ms": 0}

    def clock():
        return datetime.now(timezone.utc) + timedelta(milliseconds=skew["ms"])

    holder: dict = {}
    engine = FlowEngine(store, registry, compiled, clock, bus, {"maxRunSeconds": 600, "workerIntervalMs": interval}, wake=lambda ms: holder["worker"].wake(ms))
    worker = FlowWorker(store, engine, clock, {"workerIntervalMs": interval, "maxParallelRuns": parallel}, lambda i: holder["triggers"].index.limits(i) or compiled.max_concurrent_runs(i))
    holder["worker"] = worker

    async def audit(a):
        audits.append(a)

    triggers = FlowTriggers(store, bus, clock, scheduler=scheduler, audit=audit, wake=lambda: worker.wake())
    holder["triggers"] = triggers
    service = FlowsService(store, registry, bus, type("P", (), {"has": lambda self, n: True})(), on_run_queued=lambda: worker.wake())
    engine.versions = service.version_cache
    await triggers.start()
    worker.start()

    async def wait_for(read, ms=5000):
        end = asyncio.get_running_loop().time() + ms / 1000
        while True:
            value = await read()
            if value is not None:
                return value
            if asyncio.get_running_loop().time() > end:
                raise AssertionError("timed out waiting")
            await asyncio.sleep(0.01)

    async def finished(run_id):
        async def read():
            run = await store.get_run(run_id)
            return run if run and run["status"] in FINISHED else None
        return await wait_for(read)

    async def publish(name, definition, enable=True):
        flow = await service.create(SYSTEM_CALLER, {"name": name, "definition": definition})
        try:
            await service.publish(SYSTEM_CALLER, flow["id"])
        except FlowsError as err:
            raise AssertionError(f"{name}: {err.details.get('issues') if err.details else err.message}") from None
        if enable:
            await service.set_enabled(SYSTEM_CALLER, flow["id"], True)
            await wait_for(lambda: _ready(triggers, flow["id"]))
        return flow

    class E:
        pass

    e = E()
    e.store, e.bus, e.events, e.notes, e.ran, e.service, e.scheduler, e.audits, e.skew = store, bus, events, notes, ran, service, scheduler, audits, skew
    e.finished, e.wait_for, e.publish, e.triggers, e.worker, e.registry = finished, wait_for, publish, triggers, worker, registry

    async def stop():
        await triggers.dispose()
        await worker.drain()
        close_store()

    e.stop = stop
    return e


async def _ready(triggers, flow_id):
    return True if triggers.index.get(flow_id) else None


@pytest.mark.parametrize("kind", KINDS)
async def test_hello_manual_set_notify_end_with_an_output(kind):
    e = await e2e(kind=kind)
    definition = {
        "schema": 1,
        "nodes": [{"id": "trigger", "type": "trigger.manual", "config": {"inputSchema": {"type": "object", "properties": {"name": {"type": "string"}}}}},
                  {"id": "greeting", "type": "control.set", "config": {"values": {"text": "Hello, {{ coalesce(trigger.input.name, 'world') }}!"}}},
                  {"id": "tell", "type": "action.notify", "config": {"title": "Flows demo", "message": "{{ vars.text }}"}},
                  {"id": "done", "type": "control.end", "config": {"output": {"greeting": "{{ vars.text }}"}}}],
        "edges": [{"id": "e1", "from": "trigger", "to": "greeting", "port": "out"}, {"id": "e2", "from": "greeting", "to": "tell", "port": "out"}, {"id": "e3", "from": "tell", "to": "done", "port": "out"}],
    }
    flow = await e.publish("hello", definition, False)
    run_id = (await e.service.start_run("hello", {"input": {"name": "Ana"}}, SYSTEM_CALLER))["runId"]
    run = await e.finished(run_id)
    assert (run["status"], run["output"]) == ("completed", {"greeting": "Hello, Ana!"})
    note = e.notes.by_key[f"flows:{flow['id']}:tell"]
    assert (note["kind"], note["message"], note["title"], note["severity"]) == ("flows.notify", "Hello, Ana!", "Flows demo", "info")
    second = await e.finished((await e.service.start_run("hello", {}, SYSTEM_CALLER))["runId"])
    assert second["output"] == {"greeting": "Hello, world!"}
    assert len(e.notes.by_key) == 1 and e.notes.by_key[f"flows:{flow['id']}:tell"]["message"] == "Hello, world!"
    rows = (await e.store.list_steps(run_id, PageRequest(1, 10, 0)))["items"]
    assert [(r["nodeId"], r["status"]) for r in rows] == [("greeting", "completed"), ("tell", "completed"), ("done", "completed")]
    await e.stop()


@pytest.mark.parametrize("kind", KINDS)
async def test_an_event_flow_with_if_command_and_publish_event_the_published_event_carries_the_chain(kind):
    e = await e2e(kind=kind)
    definition = {
        "schema": 1, "permissions": ["commands:execute", "events:publish"],
        "nodes": [{"id": "trigger", "type": "trigger.event", "config": {"event": "shop:order", "filter": "data.total > 100"}},
                  {"id": "size", "type": "control.if", "config": {"condition": "trigger.data.total > 500"}},
                  {"id": "big", "type": "action.command", "config": {"command": "echo big {{ trigger.data.id }}"}},
                  {"id": "small", "type": "action.command", "config": {"command": "echo small {{ trigger.data.id }}"}},
                  {"id": "announce", "type": "action.publishEvent", "config": {"event": "shop:checked", "data": {"id": "{{ trigger.data.id }}", "said": "{{ coalesce(steps.small.output.text, steps.big.output.text) }}"}}},
                  {"id": "done", "type": "control.end", "config": {}}],
        "edges": [{"id": "e1", "from": "trigger", "to": "size", "port": "out"}, {"id": "e2", "from": "size", "to": "big", "port": "true"}, {"id": "e3", "from": "size", "to": "small", "port": "false"},
                  {"id": "e4", "from": "big", "to": "announce", "port": "out"}, {"id": "e5", "from": "small", "to": "announce", "port": "out"}, {"id": "e6", "from": "announce", "to": "done", "port": "out"}],
    }
    flow = await e.publish("check-order", definition)
    await e.bus.publish("shop:order", {"id": "A1", "total": 50}, None, options=QdEventPublishOptions(source="shop"))
    await e.bus.publish("shop:order", {"id": "B2", "total": 250}, None, options=QdEventPublishOptions(source="shop", correlation_id="chain-7", hops=2))
    await e.bus.publish("shop:order", {"id": "C3", "total": 900}, None, options=QdEventPublishOptions(source="shop"))

    async def two_checked():
        got = [x for x in e.events if x.type == "shop:checked"]
        return got if len(got) == 2 else None

    checked = await e.wait_for(two_checked)
    echoes = [r for r in e.ran if r.startswith("echo")]
    assert sorted(echoes) == ["echo big C3", "echo small B2"]
    chained = next(x for x in checked if x.data["id"] == "B2")
    assert (chained.source, chained.correlation_id, chained.hops, chained.data["said"]) == ("flows", "chain-7", 3, "small B2")
    cause = next(x for x in e.events if x.type == "shop:order" and x.data["id"] == "B2")
    assert chained.causation_id == cause.id
    runs = (await e.store.list_runs(flow_id=flow["id"], paging=PageRequest(1, 10, 0)))["items"]
    for r in runs:
        await e.finished(r["id"])
    assert len(runs) == 2
    await e.stop()


@pytest.mark.parametrize("kind", KINDS)
async def test_a_flow_that_listens_to_its_own_published_event_is_stopped_by_the_hops_limit_after_8_rounds(kind):
    e = await e2e(kind=kind)
    definition = {
        "schema": 1, "permissions": ["events:publish"],
        "nodes": [{"id": "trigger", "type": "trigger.event", "config": {"event": "loop:ping"}},
                  {"id": "again", "type": "action.publishEvent", "config": {"event": "loop:ping", "data": {"round": "{{ trigger.data.round + 1 }}"}}}],
        "edges": [{"id": "e1", "from": "trigger", "to": "again", "port": "out"}],
    }
    flow = await e.publish("echo-loop", definition)
    await e.bus.publish("loop:ping", {"round": 0}, None, options=QdEventPublishOptions(source="test"))

    async def refused():
        return True if any(a["event"] == "flows.trigger.refused" for a in e.audits) else None

    await e.wait_for(refused)
    await e.triggers.flush()
    runs = (await e.store.list_runs(flow_id=flow["id"], paging=PageRequest(1, 50, 0)))["items"]
    for r in runs:
        await e.finished(r["id"])
    runs = (await e.store.list_runs(flow_id=flow["id"], paging=PageRequest(1, 50, 0)))["items"]
    assert len(runs) == 8
    assert [x.hops for x in e.events if x.type == "loop:ping"] == [0, 1, 2, 3, 4, 5, 6, 7, 8]
    assert len([a for a in e.audits if a["event"] == "flows.trigger.refused"]) == 1
    assert all(r["status"] == "completed" for r in runs)
    await e.stop()


def weather(base: str, path: str, retries: int = 0) -> dict:
    return {
        "schema": 1, "permissions": ["http:request"], "variables": {"path": path},
        "nodes": [{"id": "trigger", "type": "trigger.schedule", "config": {"cron": "0 7 * * *", "timeZone": "Europe/Chisinau"}},
                  {"id": "forecast", "type": "action.http", "config": {"url": base + "{{ vars.path }}"}, "policy": {"retries": retries, "retryDelay": "1s"}},
                  {"id": "level", "type": "control.switch", "config": {"value": "steps.forecast.output.body.level", "cases": ["ok", "warn"]}},
                  {"id": "fine", "type": "control.set", "config": {"values": {"verdict": "fine"}}},
                  {"id": "watch", "type": "control.set", "config": {"values": {"verdict": "watch out"}}},
                  {"id": "other", "type": "control.set", "config": {"values": {"verdict": "unknown"}}},
                  {"id": "failed", "type": "control.set", "config": {"values": {"verdict": "no data: {{ steps.forecast.error.code }}"}}}],
        "edges": [{"id": "e1", "from": "trigger", "to": "forecast", "port": "out"}, {"id": "e2", "from": "forecast", "to": "level", "port": "out"},
                  {"id": "e3", "from": "forecast", "to": "failed", "port": "error"}, {"id": "e4", "from": "level", "to": "fine", "port": "case:ok"},
                  {"id": "e5", "from": "level", "to": "watch", "port": "case:warn"}, {"id": "e6", "from": "level", "to": "other", "port": "default"}],
    }


@pytest.mark.parametrize("kind", KINDS)
async def test_the_schedule_fires_the_answer_is_switched_on_a_failing_call_takes_the_error_branch(server, kind):
    base = base_of(server)
    e = await e2e(local, kind=kind)
    good = await e.publish("weather-good", weather(base, "/warn"))
    bad = await e.publish("weather-bad", weather(base, "/down"))
    good_run = await e.finished(str((await e.scheduler.fire(good["id"]))["runId"]))
    assert good_run["status"] == "completed" and good_run["state"]["vars"] == {"path": "/warn", "verdict": "watch out"} and good_run["trigger"]["kind"] == "schedule"
    bad_run = await e.finished(str((await e.scheduler.fire(bad["id"]))["runId"]))
    assert bad_run["status"] == "completed" and bad_run["state"]["vars"]["verdict"] == "no data: http_status"
    # The answer of a failed call is in the state too, so the error branch can read it
    entry = bad_run["state"]["steps"]["forecast"]
    assert entry["error"] == {"code": "http_status", "message": "HTTP 503"}
    assert entry["output"]["status"] == 503 and entry["output"]["body"] == "down" and isinstance(entry["output"]["headers"], dict)
    rows = (await e.store.list_steps(bad_run["id"], PageRequest(1, 10, 0)))["items"]
    assert rows[0]["nodeId"] == "forecast" and rows[0]["status"] == "failed" and rows[0]["output"]["status"] == 503 and rows[0]["output"]["body"] == "down"
    await e.stop()


@pytest.mark.parametrize("kind", KINDS)
async def test_an_error_branch_reads_the_body_of_the_failed_answer(server, kind):
    e = await e2e(local, kind=kind)
    definition = weather(base_of(server), "/down")
    definition["nodes"] += [{"id": "peek", "type": "control.if", "config": {"condition": "steps.forecast.output.status == 503 && steps.forecast.output.body == 'down'"}},
                            {"id": "seen", "type": "control.set", "config": {"values": {"saw": "the body"}}}]
    definition["edges"] = [{**x, "to": "peek"} if x["id"] == "e3" else x for x in definition["edges"]] + [{"id": "e7", "from": "peek", "to": "seen", "port": "true"}]
    flow = await e.publish("weather-peek", definition)
    run = await e.finished(str((await e.scheduler.fire(flow["id"]))["runId"]))
    assert run["status"] == "completed" and run["state"]["vars"]["saw"] == "the body"
    await e.stop()


@pytest.mark.parametrize("kind", KINDS)
async def test_retries_a_failing_call_and_gives_up_with_the_error_branch(server, kind):
    e = await e2e(local, kind=kind)
    flow = await e.publish("weather-retry", weather(base_of(server), "/down", 1))
    run_id = str((await e.scheduler.fire(flow["id"]))["runId"])

    async def waiting():
        run = await e.store.get_run(run_id)
        return run if run["status"] == "waiting" else None

    await e.wait_for(waiting)
    e.skew["ms"] += 2000  # the retry delay (1 s) passes on the engine's clock
    e.worker.wake()
    run = await e.finished(run_id)
    assert run["state"]["vars"]["verdict"] == "no data: http_status"
    rows = (await e.store.list_steps(run["id"], PageRequest(1, 10, 0)))["items"]
    assert rows[0]["status"] == "failed" and rows[0]["attempt"] == 2
    await e.stop()


async def test_a_flow_that_does_not_grant_what_a_step_needs_fails_with_permission_denied_and_is_not_retried():
    e = await e2e()
    definition = {"schema": 1, "nodes": [{"id": "trigger", "type": "trigger.manual", "config": {}},
                                          {"id": "say", "type": "action.command", "config": {"command": "echo hi"}, "policy": {"retries": 2, "retryDelay": "1s"}}],
                  "edges": [{"id": "e1", "from": "trigger", "to": "say", "port": "out"}]}
    flow = await e.service.create(SYSTEM_CALLER, {"name": "no-perm", "definition": definition})
    # Publishing refuses it (the definition must grant commands:execute); a version that predates the rule is simulated
    with pytest.raises(FlowsError) as info:
        await e.service.publish(SYSTEM_CALLER, flow["id"])
    assert info.value.code == "invalid_definition"
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    await e.store.insert_version({"flowId": flow["id"], "version": 1, "definition": definition, "note": None, "publishedAt": now, "publishedBy": None})
    await e.store.set_flow_state(flow["id"], {"publishedVersion": 1}, now)
    run = await e.finished((await e.service.start_run("no-perm", {}, SYSTEM_CALLER))["runId"])
    assert run["status"] == "failed" and run["error"]["code"] == "permission_denied" and run["error"]["nodeId"] == "say"
    assert e.ran == []
    row = (await e.store.list_steps(run["id"], PageRequest(1, 5, 0)))["items"][0]
    assert (row["status"], row["attempt"]) == ("failed", 1)
    await e.stop()


async def test_publish_event_refuses_a_declared_type_that_is_not_publishable_it_belongs_to_its_plugin():
    seen, step = publish_setup({"jobs:done": SimpleNamespace(permission="jobs:read", publishable=False), "user:deleted": SimpleNamespace(permission=None, publishable=False)})
    for event in ("jobs:done", "user:deleted"):
        err = await fails(step(step_ctx({"event": event})))
        assert err.code == "config_error" and "reserved" in str(err)
    assert seen == []
