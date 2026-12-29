"""``expose_to_mcp = False`` keeps a command and its sub-commands out of the MCP tools of the commands provider."""

from __future__ import annotations

from typing import Any

from fastapi.testclient import TestClient

from qodalis_server import QdMcpOptions, QdServerOptions, create_qd_server
from qodalis_server.abstractions import CliCommandProcessor
from qodalis_server.models import CliServerResponse
from qodalis_server.models.cli_server_output import CliServerTextOutput

MCP = "/api/qd/mcp"
HEADERS = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}


class _Leaf(CliCommandProcessor):
    def __init__(self, name: str, *, expose: bool | None = None, children: list | None = None) -> None:
        self._name = name
        self._expose = expose
        self._children = children

    @property
    def command(self) -> str:
        return self._name

    @property
    def description(self) -> str:
        return f"The {self._name} command"

    @property
    def processors(self) -> Any:
        return self._children

    @property
    def expose_to_mcp(self) -> bool:
        return True if self._expose is None else self._expose

    async def handle_async(self, command: Any, cancellation_event: Any = None) -> CliServerResponse:
        return CliServerResponse(exit_code=0, outputs=[CliServerTextOutput(value=self._name)])


def _tools(processors: list) -> list[str]:
    cli = create_qd_server(QdServerOptions(mcp=QdMcpOptions(), configure=lambda b: [b.add_processor(p) for p in processors] and None))
    with TestClient(cli.app) as client:
        res = client.post(MCP, headers=HEADERS, json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        assert res.status_code == 200
        return [t["name"] for t in res.json()["result"]["tools"]]


def test_default_is_true_and_a_command_is_offered():
    assert _Leaf("plain").expose_to_mcp is True
    assert "plain" in _tools([_Leaf("plain")])


def test_a_command_with_expose_to_mcp_false_and_its_sub_commands_are_not_offered():
    names = _tools([_Leaf("hidden", expose=False, children=[_Leaf("inner")]), _Leaf("shown", children=[_Leaf("leaf")])])
    assert "shown_leaf" in names
    assert "hidden_inner" not in names and "hidden" not in names


def test_the_flag_is_honoured_by_the_commands_provider_only_on_a_root():
    names = _tools([_Leaf("parent", children=[_Leaf("child", expose=False)])])
    assert "parent_child" in names
