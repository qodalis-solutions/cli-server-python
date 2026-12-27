"""The tasks and flows plugins mounted together, in either order, on one server with the users plugin: the world of the tests of section 19
(Node: tasks-flows-helpers.ts)."""

from __future__ import annotations

import asyncio
import sqlite3
import time
from contextlib import contextmanager
from typing import Any, Callable, Iterator, Optional

from fastapi.testclient import TestClient

from qodalis_cli import CliServerOptions, create_cli_server
from qodalis_cli_flows import SYSTEM_CALLER, CliFlowsBuilder
from qodalis_cli_server_abstractions import COMMANDS_EXECUTOR_SERVICE
from qodalis_cli_tasks import CliTasksBuilder
from qodalis_cli_tasks.service import DEFAULT_TASKS_SETTINGS

from .command_helpers import add_users, protect
from .tasks_api_helpers import _memoize_distributions
from .tasks_helpers import Recording, close_db, sqlite_adapter

_memoize_distributions()

TASKS = "/api/v1/qcli/tasks"
FLOWS = "/api/v1/qcli/flows"
ORDERS = ["tasks-first", "flows-first"]
DONE = ("completed", "failed", "cancelled", "timed_out")


class Both:
    def __init__(self, client: TestClient, cli: Any, tasks: Any, flows: Any, statements: list[str], ids: dict[str, str], tokens: dict[str, str], events: list[Any], users: Any) -> None:
        self.client, self.cli, self.tasks, self.flows = client, cli, tasks, flows
        self.statements, self.ids, self.tokens, self.events, self.users = statements, ids, tokens, events, users

    def run(self, coro: Any) -> Any:
        """Runs a coroutine on the loop of the app."""
        return self.client.portal.call(lambda: coro)

    def sleep(self, seconds: float) -> None:
        self.run(asyncio.sleep(seconds))

    def _call(self, prefix: str, method: str, path: str, who: Optional[str], body: Any, **kwargs: Any) -> Any:
        headers = {"Authorization": f"Bearer {self.tokens[who]}"} if who else {}
        if body is not None:
            kwargs["json"] = body
        res = self.client.request(method.upper(), f"{prefix}{path}", headers=headers, **kwargs)
        self.run(self.tasks.when_notified())
        return res

    def api(self, method: str, path: str, who: Optional[str] = None, body: Any = None, **kwargs: Any) -> Any:
        return self._call(TASKS, method, path, who, body, **kwargs)

    def flow_api(self, method: str, path: str, who: Optional[str] = None, body: Any = None, **kwargs: Any) -> Any:
        return self._call(FLOWS, method, path, who, body, **kwargs)

    def until(self, read: Callable[[], Any], what: str = "the condition", seconds: float = 10) -> Any:
        end = time.time() + seconds
        while True:
            value = read()
            if value:
                return value
            assert time.time() < end, f"timed out waiting for {what}"
            self.sleep(0.025)

    def of_type(self, type_: str) -> list[Any]:
        return [e for e in self.events if e.type == type_]

    # -- flows
    def runs_of(self, flow: str) -> list[dict[str, Any]]:
        return self.run(self.flows.service.runs(SYSTEM_CALLER, {"flow": flow, "size": 100}))["items"]

    def get_run(self, run_id: str) -> dict[str, Any]:
        return self.run(self.flows.service.run(SYSTEM_CALLER, run_id))

    def finished_run(self, run_id: str) -> dict[str, Any]:
        return self.until(lambda: (lambda r: r if r["status"] in DONE else None)(self.get_run(run_id)), f"run {run_id} to finish")

    def waiting_run(self, run_id: str) -> bool:
        return self.until(lambda: self.get_run(run_id)["status"] == "waiting", f"run {run_id} to wait")

    def start_run(self, flow: str, body: Optional[dict[str, Any]] = None) -> str:
        return self.run(self.flows.service.start_run(flow, body or {}, SYSTEM_CALLER))["runId"]

    def publish_flow(self, name: str, trigger: dict[str, Any], steps: list[dict[str, Any]], permissions: Optional[list[str]] = None, extra_edges: Optional[list[dict[str, Any]]] = None,
                     extra_nodes: Optional[list[dict[str, Any]]] = None) -> str:
        """A flow with a trigger and the given steps in a row (each leaves by ``out`` to the next; the last to ``end``), published and enabled."""
        nodes = [{"id": "trigger", **trigger}, *steps, {"id": "finish", "type": "control.end", "config": {"output": {"ok": True}}}, *(extra_nodes or [])]
        chain = ["trigger", *[s["id"] for s in steps], "finish"]
        edges = [*[{"id": f"e{i + 1}", "from": chain[i], "to": to, "port": "out"} for i, to in enumerate(chain[1:])], *(extra_edges or [])]
        flow = self.run(self.flows.service.create(SYSTEM_CALLER, {"name": name, "definition": {"schema": 1, "permissions": ["tasks:use"] if permissions is None else permissions, "nodes": nodes, "edges": edges}}))
        errors = [i for i in flow["issues"] if i["severity"] == "error"]
        assert not errors, f"flow {name}: {errors}"
        self.run(self.flows.service.publish(SYSTEM_CALLER, flow["id"], {}))
        self.run(self.flows.service.set_enabled(SYSTEM_CALLER, flow["id"], True))
        return flow["id"]

    def add_flow_member(self, key: str, flow_id: str, role: str = "member", keep: Optional[list[dict[str, Any]]] = None, who: str = "root") -> None:
        """Makes a flow a member of a project (a person with flows:read does it)."""
        current = self.api("get", f"/projects/{key}/members", who).json()["items"]
        members = [*[{"kind": m["kind"], "subjectId": m["subjectId"], "role": m["role"]} for m in current if not (m["kind"] == "flow" and m["subjectId"] == flow_id)],
                   *(keep or []), {"kind": "flow", "subjectId": flow_id, "role": role}]
        res = self.api("put", f"/projects/{key}/members", who, {"members": members})
        assert res.status_code == 200, f"members: {res.status_code} {res.text}"

    def new_project(self, who: str, key: str, **body: Any) -> dict[str, Any]:
        res = self.api("post", "/projects", who, {"key": key, "name": key, **body})
        assert res.status_code == 201, f"project {key}: {res.status_code} {res.text}"
        return res.json()

    def new_task(self, who: str, project: str, **body: Any) -> dict[str, Any]:
        res = self.api("post", "/tasks", who, {"project": project, "title": "A task", **body})
        assert res.status_code == 201, f"task: {res.status_code} {res.text}"
        return res.json()


def status_id(project: dict[str, Any], name: str) -> str:
    return next(s["id"] for s in project["statuses"] if s["name"] == name)


@contextmanager
def both(order: str = "tasks-first", store: str = "memory", users: Optional[dict[str, list[str]]] = None, only: Optional[str] = None, flows_background: bool = True,
         configure_flows: Optional[Callable[[Any], None]] = None, commands: bool = False, tasks_settings: Optional[dict[str, Any]] = None, anonymous: bool = False) -> Iterator[Both]:
    cli = create_cli_server(CliServerOptions(allow_anonymous_admin=True, notifications={"file": False}))
    tasks_builder = CliTasksBuilder().background(False).set_console_dir(False)
    if tasks_settings:
        tasks_builder.set_settings(lambda: {**DEFAULT_TASKS_SETTINGS, **tasks_settings})
    db: Optional[sqlite3.Connection] = None
    statements: list[str] = []
    if store == "sql":
        db = sqlite3.connect(":memory:", check_same_thread=False)
        rec = Recording(sqlite_adapter(db))
        statements = rec.statements
        tasks_builder.use_connection(rec)
    else:
        tasks_builder.use_memory()
    tasks = tasks_builder.build()
    flows_builder = CliFlowsBuilder().use_memory().set_console_dir(False).set_task_sweep(0)
    if not flows_background:
        flows_builder.background(False)
    if commands:
        flows_builder.set_executor(lambda: cli.builder.plugin_services.get(COMMANDS_EXECUTOR_SERVICE))
    if configure_flows:
        configure_flows(flows_builder)
    flows = flows_builder.build()
    mount = [tasks] if only == "tasks" else [flows] if only == "flows" else [flows, tasks] if order == "flows-first" else [tasks, flows]
    for plugin in mount:
        cli.mount_plugin(plugin)
    users_plugin = None if anonymous else protect(cli)
    events: list[Any] = []
    cli.event_bus.subscribe("*", events.append)
    try:
        with TestClient(cli.app) as client:
            client.portal.call(tasks.ready)
            client.portal.call(flows.store.ready)
            tokens: dict[str, str] = {}
            ids: dict[str, str] = {}
            if not anonymous:
                tokens = add_users(client, users or {})
                for name in tokens:
                    ids[name] = client.portal.call(users_plugin.user_store.get_user, name).id
            world = Both(client, cli, tasks, flows, statements, ids, tokens, events, users_plugin)
            yield world
            client.portal.call(tasks.dispose)
            client.portal.call(flows.dispose)
    finally:
        if db is not None:
            asyncio.run(close_db(db))


def step_context(flow_id: str, flow_name: str, permissions: list[str], config: dict[str, Any], **extra: Any) -> Any:
    """What the engine hands a step, for a test that runs one step by itself."""
    from datetime import datetime, timezone

    from qodalis_cli_server_abstractions import CliCaller, FlowContext, FlowStepContext

    return FlowStepContext(
        config=config,
        context=FlowContext(trigger={}, steps={}, vars={}, run={"id": "run-1", "correlationId": "corr-1", "hops": 0}, flow={"id": flow_id, "name": flow_name, "version": 1}),
        idempotency_key=extra.pop("idempotency_key", "run-1:s:1"), cancellation_event=extra.pop("cancellation_event", asyncio.Event()),
        caller=CliCaller(user_id=f"flow:{flow_name}", user_name=f"flow:{flow_name}", permissions=permissions), logger=None,
        now=lambda: datetime.now(timezone.utc), flow={"id": flow_id, "name": flow_name, "version": 1}, run_id="run-1", node_id="s", visit=extra.pop("visit", 1), **extra)


def step_of(w: "Both", type_: str) -> Any:
    return w.flows.registry.get(type_)


def run_step(w: "Both", type_: str, flow_id: str, config: dict[str, Any], permissions: Optional[list[str]] = None, **extra: Any) -> Any:
    """Runs one step; returns its result."""
    return w.run(step_of(w, type_).execute(step_context(flow_id, "unit", ["tasks:use"] if permissions is None else permissions, config, **extra)))


def step_fails(w: "Both", type_: str, flow_id: str, config: dict[str, Any], permissions: Optional[list[str]] = None, **extra: Any) -> Any:
    """Runs one step that must fail; returns the FlowStepError."""
    from qodalis_cli_server_abstractions import FlowStepError

    try:
        run_step(w, type_, flow_id, config, permissions, **extra)
    except FlowStepError as err:
        return err
    raise AssertionError(f"{type_} did not fail")
