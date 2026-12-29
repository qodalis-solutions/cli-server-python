"""The flows MCP tools: schemas and permissions, the service behind them, refusals, flows_run with wait, the server's tool list (ported from
the Node reference ``flows-mcp.test.ts``)."""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

from qodalis_server.mcp import McpCallContext
from qodalis_server_flows import SYSTEM_CALLER
from qodalis_server_flows.mcp_tools import FlowsMcpToolProvider

from .flows_api_helpers import BOOM, HELLO, rig

TOOLS = ["flows_list", "flows_get", "flows_steps", "flows_sources", "flows_schema", "flows_check_yaml", "flows_import", "flows_export", "flows_validate", "flows_save_draft", "flows_publish", "flows_set_enabled", "flows_run", "flows_runs", "flows_stats",
         "flows_run_get", "flows_run_explain", "flows_run_retry", "flows_run_cancel", "flows_actions_list", "flows_action_get", "flows_action_save", "flows_action_delete", "flows_action_test",
         "flows_tasks", "flows_task_get", "flows_task_complete"]
USERS = {
    "none": ["commands:execute"], "reader": ["commands:execute", "flows:read"], "editor": ["commands:execute", "flows:read", "flows:edit"],
    "publisher": ["commands:execute", "flows:read", "flows:publish"], "runner": ["commands:execute", "flows:read", "flows:run"],
    "dev": ["commands:execute", "flows:read", "flows:run", "flows:edit"],
}


class Mcp:
    def __init__(self, r: Any) -> None:
        self.r, self.n = r, 0

    def rpc(self, method: str, params: Any, token: str | None = None) -> Any:
        self.n += 1
        headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        return self.r.client.post("/api/qd/mcp", headers=headers, json={"jsonrpc": "2.0", "id": self.n, "method": method, "params": params})

    def call(self, name: str, args: dict, who: str) -> Any:
        return self.rpc("tools/call", {"name": name, "arguments": args}, self.r.tokens[who]).json().get("result")


def tools_of(r: Any) -> list[Any]:
    return r.flows.mcp_providers[0].get_tools(McpCallContext())


def test_every_tool_has_a_schema_its_permissions_and_the_right_hints_there_is_no_delete_tool() -> None:
    with rig(mcp=True) as r:
        tools = tools_of(r)
        assert [t.name for t in tools] == TOOLS
        for t in tools:
            assert t.input_schema["type"] == "object" and t.input_schema["additionalProperties"] is False
            assert len(t.description) > 20 and len(t.required_permissions) == 1
            assert bool((t.annotations or {}).get("destructiveHint")) == (t.name == "flows_action_delete")
        perm = {t.name: t.required_permissions[0] for t in tools}
        assert perm == {"flows_list": "flows:read", "flows_get": "flows:read", "flows_steps": "flows:read", "flows_sources": "flows:admin", "flows_schema": "flows:read", "flows_check_yaml": "flows:read", "flows_import": "flows:edit", "flows_export": "flows:read", "flows_validate": "flows:read", "flows_save_draft": "flows:edit",
                        "flows_publish": "flows:publish", "flows_set_enabled": "flows:publish", "flows_run": "flows:run", "flows_runs": "flows:read", "flows_stats": "flows:read",
                        "flows_run_get": "flows:read", "flows_run_explain": "flows:read", "flows_run_retry": "flows:run", "flows_run_cancel": "flows:run",
                        "flows_actions_list": "flows:read", "flows_action_get": "flows:read", "flows_action_save": "flows:edit", "flows_action_delete": "flows:edit", "flows_action_test": "flows:run",
                        "flows_tasks": "flows:tasks", "flows_task_get": "flows:tasks", "flows_task_complete": "flows:tasks"}
        for name in ("flows_list", "flows_get", "flows_steps", "flows_sources", "flows_schema", "flows_check_yaml", "flows_export", "flows_validate", "flows_runs", "flows_stats", "flows_run_get", "flows_run_explain", "flows_actions_list", "flows_action_get", "flows_tasks", "flows_task_get"):
            assert next(t for t in tools if t.name == name).annotations == {"readOnlyHint": True}
        import re

        assert re.search(r"validate.*save the draft.*publish.*run", next(t for t in tools if t.name == "flows_save_draft").description, re.I | re.S)
        assert next(t for t in tools if t.name == "flows_run").input_schema["properties"]["wait"]["type"] == "boolean"


def test_the_server_lists_them_per_permission_when_mcp_is_on() -> None:
    with rig(USERS, mcp=True) as r:
        m = Mcp(r)
        # the commands provider adds a tool per command (the groups `flows` and `flows runs` need no permission): only the plugin's own are counted
        own = {(t.name, t.description) for t in tools_of(r)}

        def names(token: str) -> list[str]:
            res = m.rpc("tools/list", {}, token).json()["result"]["tools"]
            return sorted(t["name"] for t in res if (t["name"], t["description"]) in own)

        assert names(r.tokens["root"]) == sorted(TOOLS)
        assert names(r.tokens["none"]) == []
        assert names(r.tokens["reader"]) == ["flows_action_get", "flows_actions_list", "flows_check_yaml", "flows_export", "flows_get", "flows_list", "flows_run_explain", "flows_run_get", "flows_runs", "flows_schema", "flows_stats", "flows_steps", "flows_validate"]
        assert names(r.tokens["runner"]) == ["flows_action_get", "flows_action_test", "flows_actions_list", "flows_check_yaml", "flows_export", "flows_get", "flows_list", "flows_run", "flows_run_cancel", "flows_run_explain", "flows_run_get", "flows_run_retry", "flows_runs", "flows_schema", "flows_stats", "flows_steps", "flows_validate"]


def test_save_validate_publish_run_queued_and_with_wait_runs_run_get_retry_cancel_enable_they_call_the_service() -> None:
    with rig(USERS, mcp=True) as r:
        m = Mcp(r)
        s = r.flows.service
        saved = m.call("flows_save_draft", {"name": "hello", "title": "Hello", "definition": HELLO}, "editor")
        assert saved["isError"] is False and saved["structuredContent"]["name"] == "hello" and saved["structuredContent"]["draftRevision"] == 1
        again = m.call("flows_save_draft", {"name": "hello", "title": "Hello 2", "definition": HELLO, "expectedRevision": 1}, "editor")
        assert again["structuredContent"]["title"] == "Hello 2" and again["structuredContent"]["draftRevision"] == 2
        stale = m.call("flows_save_draft", {"name": "hello", "definition": HELLO, "expectedRevision": 1}, "editor")
        assert stale["isError"] is True and stale["structuredContent"]["error"] == "conflict"
        assert m.call("flows_validate", {"name": "hello"}, "reader")["structuredContent"] == {"valid": True, "issues": []}
        bad = m.call("flows_validate", {"name": "hello", "definition": {"schema": 1, "nodes": [{"id": "x", "type": "nope.type", "config": {}}], "edges": []}}, "reader")
        assert bad["structuredContent"]["valid"] is False
        assert m.call("flows_publish", {"name": "hello", "note": "n"}, "publisher")["structuredContent"] == {"version": 1, "issues": []}
        assert m.call("flows_set_enabled", {"name": "hello", "enabled": True}, "publisher")["structuredContent"]["enabled"] is True
        assert m.call("flows_set_enabled", {"name": "hello", "enabled": False}, "publisher")["structuredContent"]["enabled"] is False

        queued = m.call("flows_run", {"name": "hello", "input": {"name": "Ana"}}, "runner")
        assert queued["structuredContent"]["runId"]
        waited = m.call("flows_run", {"name": "hello", "input": {"name": "Ana"}, "wait": True}, "runner")
        sc = waited["structuredContent"]
        assert waited["isError"] is False and sc["status"] == "completed" and sc["finished"] is True and sc["output"] == {"greeting": "Hello, Ana!"}
        assert [x["nodeId"] for x in sc["steps"]] == ["set", "done"] and "state" not in sc

        listed = m.call("flows_list", {"q": "hel"}, "reader")
        expected = json.loads(json.dumps(r.client.portal.call(lambda: s.list(SYSTEM_CALLER, {"q": "hel"}))))
        # the reader cannot start flows by hand: ``canRun`` follows the caller
        assert [i["canRun"] for i in listed["structuredContent"]["items"]] == [False] and [i["canRun"] for i in expected["items"]] == [True]
        assert [{k: v for k, v in i.items() if k != "canRun"} for i in listed["structuredContent"]["items"]] == [{k: v for k, v in i.items() if k != "canRun"} for i in expected["items"]]
        assert len(m.call("flows_get", {"name": "hello"}, "reader")["structuredContent"]["definition"]["nodes"]) == 3
        assert "control.if" in [x["type"] for x in m.call("flows_steps", {}, "reader")["structuredContent"]["items"]]
        assert m.call("flows_runs", {"flow": "hello", "status": "completed"}, "reader")["structuredContent"]["total"] == 2
        stats = m.call("flows_stats", {"range": "1h"}, "reader")
        assert stats["isError"] is False and stats["structuredContent"]["range"] == "1h" and stats["structuredContent"]["bucketSeconds"] == 60 and stats["structuredContent"]["runs"]["completed"] == 2
        bad = m.call("flows_stats", {"range": "2h"}, "reader")
        assert bad["isError"] is True and bad["structuredContent"]["error"] == "invalid_field"
        assert m.call("flows_stats", {}, "reader")["structuredContent"]["range"] == "24h"
        assert m.call("flows_stats", {"range": None}, "reader")["structuredContent"]["range"] == "24h"
        got = m.call("flows_run_get", {"id": sc["id"]}, "reader")["structuredContent"]
        assert got["status"] == "completed" and got["stepsTotal"] == 2 and len(got["steps"]) == 2

        r.make("boom", BOOM)
        failed = m.call("flows_run", {"name": "boom", "wait": True}, "runner")["structuredContent"]
        assert failed["status"] == "failed" and failed["finished"] is True
        explained = m.call("flows_run_explain", {"id": failed["id"]}, "reader")["structuredContent"]
        assert explained["status"] == "failed" and explained["debug"] is False and explained["failingStep"]["nodeId"] and explained["failingStep"]["error"]["code"] and explained["steps"]
        assert "waitingFor" not in explained and m.call("flows_runs", {"debug": True}, "reader")["structuredContent"]["total"] == 0
        assert m.call("flows_run_retry", {"id": failed["id"]}, "runner")["isError"] is False
        assert m.call("flows_run_cancel", {"id": sc["id"]}, "runner")["structuredContent"]["error"] == "not_cancellable"
        # a draft run needs flows:edit as well
        r.make("only-draft", HELLO, publish=False)
        assert m.call("flows_run", {"name": "only-draft", "draft": True}, "runner")["isError"] is True
        draft = m.call("flows_run", {"name": "only-draft", "draft": True, "wait": True}, "dev")
        assert draft["structuredContent"]["status"] == "completed"


def test_a_call_without_the_permission_is_refused() -> None:
    with rig(USERS, mcp=True) as r:
        m = Mcp(r)
        r.make("hello")
        denied = [("flows_list", {}, "none"), ("flows_save_draft", {"name": "x", "definition": HELLO}, "reader"), ("flows_publish", {"name": "hello"}, "editor"),
                  ("flows_set_enabled", {"name": "hello", "enabled": True}, "reader"), ("flows_run", {"name": "hello"}, "reader"), ("flows_run_cancel", {"id": "x"}, "publisher")]
        for name, args, who in denied:
            res = m.rpc("tools/call", {"name": name, "arguments": args}, r.tokens[who]).json()
            assert "error" in res or res["result"]["isError"] is True, name
        # the service checks again with the same caller when a tool is called directly
        publish = next(t for t in tools_of(r) if t.name == "flows_publish")
        auth = SimpleNamespace(user=SimpleNamespace(id="u", name="u"), permissions=["flows:read"], can=lambda p: p == "flows:read")
        direct = r.client.portal.call(lambda: publish.call({"name": "hello"}, McpCallContext(auth=auth)))
        assert direct.is_error is True and direct.structured["error"] == "forbidden"


def test_yaml_tools_schema_check_import_export_and_save_draft_with_yaml() -> None:
    with rig(USERS, mcp=True) as r:
        m = Mcp(r)
        yaml = "name: shout\ntitle: Shout\ntrigger:\n  type: manual\nsteps:\n  - id: a\n    type: set\n    values: {n: 1}\n  - id: done\n    type: end\n"
        schema = m.call("flows_schema", {}, "reader")
        assert schema["structuredContent"]["$schema"] == "https://json-schema.org/draft/2020-12/schema"
        checked = m.call("flows_check_yaml", {"yaml": yaml}, "reader")
        assert checked["structuredContent"]["errors"] == [] and checked["structuredContent"]["flows"][0]["name"] == "shout"
        bad = m.call("flows_check_yaml", {"yaml": "name: x\nfoo: 1\n"}, "reader")
        assert (bad["structuredContent"]["errors"][0]["line"], bad["structuredContent"]["errors"][0]["column"], bad["structuredContent"]["errors"][0]["code"]) == (2, 1, "unknown_key")
        denied = m.rpc("tools/call", {"name": "flows_import", "arguments": {"yaml": yaml}}, r.tokens["reader"]).json()
        assert "error" in denied or denied["result"]["isError"] is True
        imported = m.call("flows_import", {"yaml": yaml}, "editor")
        assert [(f["name"], f["created"]) for f in imported["structuredContent"]["flows"]] == [("shout", True)]
        failed = m.call("flows_import", {"yaml": "name: z\ntrigger: manual\n"}, "editor")
        assert failed["isError"] is True and failed["structuredContent"]["error"] == "invalid_yaml" and failed["structuredContent"]["errors"][0]["code"] == "invalid_type"
        exported = m.call("flows_export", {"name": "shout"}, "reader")
        assert exported["structuredContent"]["yaml"] == r.client.portal.call(lambda: r.flows.service.to_yaml(SYSTEM_CALLER, {"ids": ["shout"]}))["yaml"]
        saved = m.call("flows_save_draft", {"name": "viayaml", "yaml": yaml.replace("name: shout", "name: viayaml")}, "editor")
        assert saved["structuredContent"]["name"] == "viayaml" and saved["structuredContent"]["title"] == "Shout"
        assert m.call("flows_save_draft", {"name": "other", "yaml": yaml}, "editor")["isError"] is True
        assert m.call("flows_save_draft", {"name": "viayaml", "yaml": yaml, "definition": HELLO, "expectedRevision": 1}, "editor")["isError"] is True
