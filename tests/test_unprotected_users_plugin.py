"""A server with the users plugin whose ``protectServer`` is off (accounts and sessions exist, the routes are open).  The tool service and the refusal of
anonymous administration follow ``protectServer`` (as on the Node server), not the fact that a users plugin is loaded."""

from __future__ import annotations

from typing import Any

from fastapi.testclient import TestClient

from qodalis_server import QdServerOptions, QdServerRestartOptions, create_qd_server
from qodalis_server.tools import QD_TOOLS_SERVICE
from qodalis_server.mcp import McpTool, McpToolResult, object_schema
from qodalis_server_users import QdUsersBuilder

from .command_helpers import ROOT_PASS, V1, login


def build(protect_server: bool, **options: Any) -> Any:
    runtime = {"env": {}, "exists": lambda _p: False, "read_file": lambda _p: None, "exit": lambda _c: None, "exec": lambda *_a: None, "find_server": lambda: None}
    result = create_qd_server(QdServerOptions(restart=QdServerRestartOptions(mode="exit", runtime=runtime), **options))

    async def call(_a: dict[str, Any], _c: Any) -> McpToolResult:
        return McpToolResult(text="ran")

    class Provider:
        name = "p"

        def get_tools(self, _c: Any) -> list[McpTool]:
            return [McpTool(name="a_tool", description="a tool", input_schema=object_schema({}, []), call=call)]

    result.mcp.add_provider(Provider())
    users = QdUsersBuilder().set_default_admin_password(ROOT_PASS).set_rate_limit(10_000).set_min_password_length(4).set_protect_server(protect_server).build()
    result.mount_plugin(users)
    return result


def test_an_anonymous_caller_is_refused_an_admin_route_unless_allow_anonymous_admin_is_set() -> None:
    url, body = f"{V1}/connections", {"name": "x", "type": "nothing", "settings": {}}
    with TestClient(build(False).app) as c:
        res = c.post(url, json=body)
        assert res.status_code == 403, res.text
    with TestClient(build(False, allow_anonymous_admin=True).app) as c:
        # past the refusal (the type does not exist)
        assert c.post(url, json=body).status_code != 403


def test_an_anonymous_restart_is_refused_unless_allow_anonymous_admin_is_set_and_a_signed_in_account_still_restarts() -> None:
    with TestClient(build(False).app) as c:
        res = c.post(f"{V1}/server/restart")
        assert res.status_code == 403 and res.json()["error"].startswith("restart needs sign-in"), res.text
    # (an unprotected server does not identify a bearer token: its routes are open, as on Node; a signed-in account restarts on a protected one)
    with TestClient(build(True).app) as c:
        assert c.post(f"{V1}/server/restart").status_code == 401
        token = login(c, "root", ROOT_PASS)
        assert c.post(f"{V1}/server/restart", headers={"Authorization": f"Bearer {token}"}).status_code == 202
    with TestClient(build(False, allow_anonymous_admin=True).app) as c:
        assert c.post(f"{V1}/server/restart").status_code == 202


async def test_the_tool_service_lists_tools_for_a_caller_less_call_on_an_unprotected_server_and_none_on_a_protected_one() -> None:
    for protect_server, expected in ((False, True), (True, False)):
        result = build(protect_server, allow_anonymous_admin=True)
        with TestClient(result.app):
            pass
        tools = result.builder.plugin_services.get(QD_TOOLS_SERVICE)
        assert ([t.name for t in await tools.list(None)].count("a_tool") == 1) is expected and (await tools.list(None) != []) is expected
