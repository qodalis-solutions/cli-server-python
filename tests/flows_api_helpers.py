"""Helpers of the flows API, commands and MCP tests: a server with the flows plugin (memory store) behind the users plugin, with one
user per permission set, and a poll for a run to finish."""

from __future__ import annotations

import time
from contextlib import contextmanager
from typing import Any, Iterator, Optional

from fastapi.testclient import TestClient

from qodalis_server import QdServerOptions, create_qd_server
from qodalis_server_flows import QdFlowsBuilder

from .command_helpers import add_users, protect

V1 = "/api/v1/qd"
F = f"{V1}/flows"
ALL = ["flows:read", "flows:edit", "flows:publish", "flows:run", "flows:admin"]

HELLO = {
    "schema": 1,
    "nodes": [
        {"id": "trigger", "type": "trigger.manual", "config": {}},
        {"id": "set", "type": "control.set", "config": {"values": {"text": "Hello, {{ coalesce(trigger.input.name, 'world') }}!"}}},
        {"id": "done", "type": "control.end", "config": {"output": {"greeting": "{{ vars.text }}"}}},
    ],
    "edges": [{"id": "e1", "from": "trigger", "to": "set", "port": "out"}, {"id": "e2", "from": "set", "to": "done", "port": "out"}],
}
BOOM = {"schema": 1, "nodes": [{"id": "trigger", "type": "trigger.manual", "config": {}}, {"id": "bad", "type": "control.fail", "config": {"message": "no luck"}}],
        "edges": [{"id": "e1", "from": "trigger", "to": "bad", "port": "out"}]}
WAITER = {"schema": 1, "nodes": [{"id": "trigger", "type": "trigger.manual", "config": {}}, {"id": "w", "type": "control.wait", "config": {"duration": "1h"}}, {"id": "done", "type": "control.end", "config": {}}],
          "edges": [{"id": "e1", "from": "trigger", "to": "w", "port": "out"}, {"id": "e2", "from": "w", "to": "done", "port": "out"}]}


class Rig:
    def __init__(self, client: TestClient, cli: Any, flows: Any, tokens: dict[str, str]) -> None:
        self.client, self.cli, self.flows, self.tokens = client, cli, flows, tokens

    def headers(self, who: Optional[str]) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.tokens[who]}"} if who else {}

    def api(self, method: str, path: str, who: Optional[str] = None, body: Any = None, **kwargs: Any) -> Any:
        if body is not None:
            kwargs["json"] = body
        return self.client.request(method.upper(), f"{F}{path}", headers=self.headers(who), **kwargs)

    def finished(self, run_id: str, who: Optional[str] = None) -> dict[str, Any]:
        for _ in range(200):
            run = self.api("get", f"/runs/{run_id}", who).json()
            if run["status"] in ("completed", "failed", "cancelled", "timed_out"):
                return run
            time.sleep(0.02)
        raise AssertionError("the run did not finish")

    def make(self, name: str, definition: Any = HELLO, publish: bool = True) -> str:
        from qodalis_server_flows import SYSTEM_CALLER
        import asyncio

        async def go() -> str:
            flow = await self.flows.service.create(SYSTEM_CALLER, {"name": name, "definition": definition})
            if publish:
                await self.flows.service.publish(SYSTEM_CALLER, name, {})
            return flow["id"]

        return self.client.portal.call(go)


@contextmanager
def rig(users: Optional[dict[str, list[str]]] = None, configure: Any = None, mcp: bool = False, **server: Any) -> Iterator[Rig]:
    cli = create_qd_server(QdServerOptions(allow_anonymous_admin=True, mcp=mcp, **server))
    builder = QdFlowsBuilder().use_memory().set_console_dir(False)
    if configure:
        configure(builder)
    flows = builder.build()
    cli.mount_plugin(flows)
    if users is not None:
        protect(cli)
    with TestClient(cli.app) as client:
        tokens = add_users(client, users) if users is not None else {}
        yield Rig(client, cli, flows, tokens)
