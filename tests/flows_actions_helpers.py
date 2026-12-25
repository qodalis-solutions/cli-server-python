"""A server with the flows plugin, a command executor and a local HTTP server, for the custom action tests."""

from __future__ import annotations

import functools
import json
import threading
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable, Iterator, Optional

from fastapi.testclient import TestClient

from qodalis_cli import CliServerOptions, create_cli_server
from qodalis_cli_flows import SYSTEM_CALLER, CliFlowsBuilder
from qodalis_cli_server_abstractions import COMMANDS_EXECUTOR_SERVICE, guarded_fetch

F = "/api/v1/qcli/flows"
SECRET = "desk-token-4711"
MANUAL = {"id": "trigger", "type": "trigger.manual", "config": {}}


def flow_with(step_type: str, config: dict[str, Any], permissions: Optional[list[str]] = None, on_error: bool = False) -> dict[str, Any]:
    nodes: list[dict[str, Any]] = [MANUAL, {"id": "act", "type": step_type, "config": config, **({"policy": {"onError": "branch"}} if on_error else {})},
                                   {"id": "done", "type": "control.end", "config": {"output": {"out": "{{ steps.act.output }}"}}}]
    edges: list[dict[str, Any]] = [{"id": "e1", "from": "trigger", "to": "act", "port": "out"}, {"id": "e2", "from": "act", "to": "done", "port": "out"}]
    if on_error:
        nodes.append({"id": "failed", "type": "control.end", "config": {"output": {"error": "{{ steps.act.error.code }}", "body": "{{ steps.act.output.body }}"}}})
        edges.append({"id": "e3", "from": "act", "to": "failed", "port": "error"})
    out: dict[str, Any] = {"schema": 1, "nodes": nodes, "edges": edges}
    if permissions:
        out["permissions"] = permissions
    return out


class ActionsRig:
    def __init__(self, cli: Any, flows: Any, client: TestClient, base_url: str) -> None:
        self.cli, self.flows, self.client, self.base_url = cli, flows, client, base_url
        self.requests: list[dict[str, Any]] = []
        self.answer: dict[str, Any] = {"status": 200, "body": {"id": "T-1"}}
        self.ran: list[str] = []

    def call(self, coro: Any) -> Any:
        return self.client.portal.call(lambda: coro)

    def make(self, definition: dict[str, Any]) -> Any:
        return self.call(self.flows.actions.create(SYSTEM_CALLER, {"definition": definition}))

    def publish(self, name: str, definition: dict[str, Any]) -> Any:
        async def go() -> Any:
            flow = await self.flows.service.create(SYSTEM_CALLER, {"name": name, "definition": definition})
            await self.flows.service.publish(SYSTEM_CALLER, flow["id"], {})
            return flow

        return self.client.portal.call(go)

    def run(self, name: str, input: Optional[dict[str, Any]] = None) -> dict[str, Any]:  # noqa: A002
        async def go() -> Any:
            started = await self.flows.service.start_run(name, {"input": input or {}}, SYSTEM_CALLER)
            return await self.flows.service.wait_for_run(SYSTEM_CALLER, started["runId"], timeout_ms=15_000, poll_ms=20)

        return self.client.portal.call(go)


@contextmanager
def actions_rig(configure: Optional[Callable[[CliFlowsBuilder], None]] = None, refresh: float = 0) -> Iterator[ActionsRig]:
    holder: dict[str, ActionsRig] = {}

    class Handler(BaseHTTPRequestHandler):
        def _any(self) -> None:
            size = int(self.headers.get("content-length") or 0)
            body = self.rfile.read(size).decode() if size else ""
            r = holder["rig"]
            r.requests.append({"method": self.command, "url": self.path, "headers": {k.lower(): v for k, v in self.headers.items()}, "body": body})
            data = json.dumps(r.answer["body"]).encode()
            self.send_response(r.answer["status"])
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        do_GET = do_POST = do_PUT = do_DELETE = _any

        def log_message(self, *args: Any) -> None:  # silence
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    ran: list[str] = []
    from qodalis_cli_server_abstractions import CliCommandProcessor

    class Echo(CliCommandProcessor):
        command = "echo"
        description = "echo"
        accepts_value = True
        value_required = False

        async def handle_async(self, command: Any, cancellation_event: Any = None) -> str:
            ran.append(f"echo {command.value or ''}")
            return str(command.value or "")

    class Boom(CliCommandProcessor):
        command = "boom"
        description = "boom"

        async def handle_async(self, command: Any, cancellation_event: Any = None) -> str:
            raise RuntimeError("it broke")

    cli = create_cli_server(CliServerOptions(allow_anonymous_admin=True, configure=lambda b: (b.add_processor(Echo()), b.add_processor(Boom()))))
    builder = (CliFlowsBuilder().use_memory().set_console_dir(False).set_http_client(functools.partial(guarded_fetch, allow_private=True)).set_secrets({"desk": SECRET})
               .set_action_refresh(refresh).set_executor(lambda: cli.builder.plugin_services.get(COMMANDS_EXECUTOR_SERVICE)))
    if configure:
        configure(builder)
    flows = builder.build()
    cli.mount_plugin(flows)
    try:
        with TestClient(cli.app) as client:
            r = ActionsRig(cli, flows, client, f"http://127.0.0.1:{server.server_address[1]}")
            r.ran = ran
            holder["rig"] = r
            yield r
    finally:
        server.shutdown()
        server.server_close()
