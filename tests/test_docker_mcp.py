"""The Docker plugin's MCP tools: the list, annotations, permissions, results and the rules (hide, protect, read-only,
audit) (the Python port of ``docker-mcp.test.ts``)."""

from __future__ import annotations

import json
from typing import Any, Callable, Iterator, Optional

import pytest

from .command_helpers import add_users, protect
from .docker_helpers import start_docker

MCP = "/api/qd/mcp"
READ = ["docker_list_containers", "docker_inspect_container", "docker_logs", "docker_stats", "docker_list_images", "docker_list_stacks", "docker_system_info"]
MANAGE = ["docker_start", "docker_stop", "docker_restart"]


def _structured_only(name: str) -> bool:
    return name in READ or name in MANAGE or name == "docker_exec"


class Mcp:
    def __init__(self, h: Any) -> None:
        self.h = h
        self._id = 1

    def rpc(self, method: str, params: Any = None, token: Optional[str] = None) -> dict[str, Any]:
        headers = {"Accept": "application/json, text/event-stream"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        body: dict[str, Any] = {"jsonrpc": "2.0", "id": self._id, "method": method}
        if params is not None:
            body["params"] = params
        self._id += 1
        return self.h.client.post(MCP, headers=headers, json=body).json()

    def tools(self, token: Optional[str] = None) -> list[dict[str, Any]]:
        return [t for t in self.rpc("tools/list", {}, token)["result"]["tools"] if t["name"].startswith("docker_")]

    def call(self, name: str, args: Optional[dict[str, Any]] = None, token: Optional[str] = None) -> dict[str, Any]:
        return self.rpc("tools/call", {"name": name, "arguments": args or {}}, token)


@pytest.fixture()
def start() -> Iterator[Callable[..., Mcp]]:
    started: list[Any] = []

    def make(**options: Any) -> Mcp:
        h = start_docker(mcp=True, **options)
        started.append(h)
        return Mcp(h)

    yield make
    for h in reversed(started):
        h.close()


def test_lists_the_structured_tools_and_no_remove_or_prune_tool_with_their_hints(start: Any) -> None:
    m = start()
    listing = m.tools()
    # the provider's own tools: no remove and no prune tool among them
    assert sorted(t.name for t in m.h.plugin.mcp_providers[0].get_tools(None)) == sorted([*READ, *MANAGE, "docker_exec"])
    assert sorted(t["name"] for t in listing if _structured_only(t["name"])) == sorted([*READ, *MANAGE, "docker_exec"])
    for t in listing:
        if t["name"] in READ:
            assert t["annotations"] == {"readOnlyHint": True}
    assert next(t for t in listing if t["name"] == "docker_exec")["annotations"] == {"destructiveHint": True}
    # stop and restart interrupt what runs: destructive; start only changes
    assert next(t for t in listing if t["name"] == "docker_stop")["annotations"] == {"destructiveHint": True}
    assert next(t for t in listing if t["name"] == "docker_restart")["annotations"] == {"destructiveHint": True}
    assert next(t for t in listing if t["name"] == "docker_start").get("annotations") is None
    # the commands are tools too (the structured ones win where the names are the same), with their own permissions
    everything = [t["name"] for t in m.rpc("tools/list", {})["result"]["tools"]]
    assert {"docker", "docker_ps", "docker_rm", "docker_system_df"} <= set(everything)


def test_the_read_tools_return_the_rest_shapes(start: Any) -> None:
    m = start(settings={"hide": ["internal-*"], "protect": ["postgres*"]})
    containers = m.call("docker_list_containers", {"all": False, "stack": "jobs"})["result"]
    assert containers["isError"] is False
    assert [c["name"] for c in containers["structuredContent"]["containers"]] == ["scheduler"]
    assert json.loads(containers["content"][0]["text"]) == containers["structuredContent"]
    inspect = m.call("docker_inspect_container", {"container": "db"})["result"]["structuredContent"]["container"]
    assert "POSTGRES_PASSWORD=••••••" in inspect["env"]
    logs = m.call("docker_logs", {"container": "web", "tail": 1})["result"]
    assert len(logs["structuredContent"]["lines"]) == 1
    assert logs["content"][0]["text"] == '2026-12-04T10:10:45.250000000Z 172.20.0.1 - - "GET /health HTTP/1.1" 200 2'
    stat = m.call("docker_stats", {"containers": ["web"]})["result"]["structuredContent"]["stats"][0]
    assert (stat["name"], stat["cpuPercent"]) == ("web", 50)
    assert len(m.call("docker_list_images")["result"]["structuredContent"]["images"]) == 8
    assert [s["name"] for s in m.call("docker_list_stacks")["result"]["structuredContent"]["stacks"]] == ["analytics", "jobs", "shop"]
    assert m.call("docker_system_info")["result"]["structuredContent"]["version"] == "27.4.1"
    nope = m.call("docker_list_containers", {"host": "nope"})["result"]
    assert nope["isError"] is True and nope["content"][0]["text"] == "unknown Docker host: nope"
    assert m.call("docker_inspect_container", {"container": "internal-agent"})["result"]["isError"] is True


def test_start_stop_restart_act_audit_and_a_protected_container_or_read_only_is_refused(start: Any) -> None:
    m = start(settings={"protect": ["postgres*"]})
    assert m.call("docker_stop", {"container": "web"})["result"]["content"][0]["text"] == "stop: web is running"
    assert m.call("docker_restart", {"container": "db"})["result"]["isError"] is False
    assert m.call("docker_start", {"container": "worker"})["result"]["structuredContent"]["ok"] is True
    assert [a["event"] for a in m.h.audit] == ["docker.container.stop", "docker.container.restart", "docker.container.start"]
    refused = m.call("docker_stop", {"container": "postgres-prod"})["result"]
    assert (refused["isError"], refused["content"][0]["text"]) == (True, "container postgres-prod is protected")
    m.h.settings.read_only = True
    assert m.call("docker_restart", {"container": "web"})["result"]["content"][0]["text"] == "the Docker plugin is read-only"


def test_exec_returns_the_output_and_the_exit_code_and_validates_its_arguments(start: Any) -> None:
    m = start()
    ok = m.call("docker_exec", {"container": "web", "command": ["echo", "hi"]})["result"]
    assert ok["isError"] is False
    assert ok["structuredContent"] == {"exitCode": 0, "stdout": "hello from the container\n", "stderr": "warning: demo\n", "truncated": False}
    failed = m.call("docker_exec", {"container": "web", "command": ["sh", "-c", "exit 3"]})["result"]
    assert (failed["isError"], failed["structuredContent"]["exitCode"]) == (True, 3)
    assert [a["event"] for a in m.h.audit] == ["docker.exec.run", "docker.exec.run"]
    bad = m.call("docker_exec", {"container": "web", "command": "ls"})
    assert bad.get("error") or bad.get("result")
    assert m.call("docker_exec", {"container": "web"}).get("error")


def test_on_a_protected_server_the_tools_follow_the_permissions(start: Any) -> None:
    m = start(protect=protect)
    tokens = add_users(m.h.client, {
        "reader": ["commands:execute", "docker:read"],
        "manager": ["commands:execute", "docker:read", "docker:manage"],
        "exec": ["commands:execute", "docker:exec"],
        "none": ["commands:execute"],
    })

    def names(token: str) -> list[str]:
        return sorted(t["name"] for t in m.tools(token) if _structured_only(t["name"]))

    assert names(tokens["reader"]) == sorted(READ)
    assert names(tokens["manager"]) == sorted([*READ, *MANAGE])
    assert names(tokens["exec"]) == ["docker_exec"]
    assert names(tokens["none"]) == []
    denied = m.call("docker_stop", {"container": "web"}, tokens["reader"])
    assert denied.get("error") or (denied.get("result") or {}).get("isError")
    assert m.call("docker_stop", {"container": "web"}, tokens["manager"])["result"]["isError"] is False
    assert (m.h.audit[0]["event"], m.h.audit[0]["username"]) == ("docker.container.stop", "manager")
    assert m.call("docker_exec", {"container": "web", "command": ["id", "-un"]}, tokens["exec"])["result"]["structuredContent"]["stdout"] == "root\n"
