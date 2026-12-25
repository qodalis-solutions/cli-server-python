"""A server with the flows plugin behind the users plugin and one user per permission set, for the tasks tests (ports of Node's flows-tasks tests)."""

from __future__ import annotations

import asyncio
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Iterator, Optional

from fastapi.testclient import TestClient

from qodalis_cli import CliServerOptions, create_cli_server
from qodalis_cli_flows import SYSTEM_CALLER, CliFlowsBuilder

from .command_helpers import add_users, protect

F = "/api/v1/qcli/flows"
PERMS = {
    "ann": ["flows:read", "flows:tasks", "commands:execute"],
    "bob": ["flows:tasks"],
    "cara": ["flows:read", "flows:tasks", "flows:admin", "flows:run", "flows:edit", "flows:publish"],
    "dave": ["flows:read"],
    "eve": ["flows:tasks"],
}


def flow_of(**task: Any) -> dict[str, Any]:
    edges = [{"id": "e1", "from": "trigger", "to": "ask", "port": "out"}, {"id": "e2", "from": "ask", "to": "yes", "port": "approve"}, {"id": "e3", "from": "ask", "to": "no", "port": "reject"}]
    if "due" in task:
        edges.append({"id": "e4", "from": "ask", "to": "late", "port": "timeout"})
    return {"schema": 1, "nodes": [
        {"id": "trigger", "type": "trigger.manual", "config": {"params": [{"name": "amount", "type": "number", "default": 5}, {"name": "manager", "type": "string", "default": "ann"}]}},
        {"id": "ask", "type": "human.task", "config": {"title": "Approve {{ trigger.input.amount }}", "description": "Please look", "actors": {"groups": ["anns"]},
                                                       "form": [{"name": "note", "type": "text", "required": True}], **task}},
        {"id": "yes", "type": "control.end", "config": {"output": {"result": "approved", "note": "{{ steps.ask.output.values.note }}", "by": "{{ steps.ask.output.completedBy.name }}"}}},
        {"id": "no", "type": "control.end", "config": {"output": {"result": "rejected"}}},
        {"id": "late", "type": "control.end", "config": {"output": {"result": "late"}}}], "edges": edges}


class TasksRig:
    def __init__(self, client: TestClient, cli: Any, flows: Any, tokens: dict[str, str], clock: "Clock") -> None:
        self.client, self.cli, self.flows, self.tokens, self.clock = client, cli, flows, tokens, clock
        self.events: list[str] = []

    def api(self, method: str, path: str, who: Optional[str] = None, body: Any = None) -> Any:
        headers = {"Authorization": f"Bearer {self.tokens[who]}"} if who else {}
        kwargs = {"json": body} if body is not None else ({"json": {}} if method.lower() == "post" else {})
        return self.client.request(method.upper(), f"{F}{path}", headers=headers, **kwargs)

    def call(self, coro: Any) -> Any:
        return self.client.portal.call(lambda: coro)

    def wake(self) -> None:
        self.client.portal.call(lambda: self.flows.worker.wake(0))

    def make(self, name: str, definition: Optional[dict[str, Any]] = None, **task: Any) -> Any:
        async def go() -> Any:
            flow = await self.flows.service.create(SYSTEM_CALLER, {"name": name, "definition": definition or flow_of(**task)})
            await self.flows.service.publish(SYSTEM_CALLER, flow["id"], {})
            return flow

        return self.call(go())

    def start(self, name: str, **input: Any) -> str:
        return self.call(self.flows.service.start_run(name, {"input": input}, SYSTEM_CALLER))["runId"]

    def wait_for(self, read: Callable[[], Any], seconds: float = 8) -> Any:
        until = time.time() + seconds
        while True:
            value = read()
            if value:
                return value
            assert time.time() < until, "timed out waiting"
            self.call(asyncio.sleep(0.015))

    def run_done(self, run_id: str) -> dict[str, Any]:
        return self.wait_for(lambda: (lambda r: r if r["status"] in ("completed", "failed", "cancelled", "timed_out") else None)(self.call(self.flows.service.run(SYSTEM_CALLER, run_id))))

    def first_task(self, who: str = "cara") -> dict[str, Any]:
        return self.wait_for(lambda: (self.api("get", "/tasks?scope=all", who).json().get("items") or [None])[0])

    def user_id(self, name: str) -> str:
        return self.call(self.users.user_store.get_user(name)).id

    @property
    def users(self) -> Any:
        return self._users


class Clock:
    def __init__(self) -> None:
        self.skew = timedelta(0)

    def now(self) -> datetime:
        return datetime.now(timezone.utc) + self.skew


@contextmanager
def tasks_rig(configure: Any = None) -> Iterator[TasksRig]:
    cli = create_cli_server(CliServerOptions(allow_anonymous_admin=True, mcp=True))
    clock = Clock()
    builder = CliFlowsBuilder().use_memory().set_console_dir(False).set_task_sweep(0).set_notifications(lambda: cli.builder.notifications).set_clock(clock.now)
    if configure:
        configure(builder, clock)
    flows = builder.build()
    cli.mount_plugin(flows)
    users = protect(cli)
    with TestClient(cli.app) as client:
        tokens = add_users(client, PERMS)
        r = TasksRig(client, cli, flows, tokens, clock)
        r._users = users
        cli.event_bus.subscribe("flow:*", lambda e: r.events.append(e.type) if e.type.startswith("flow:task-") else None)
        yield r
