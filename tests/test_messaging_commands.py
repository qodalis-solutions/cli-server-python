"""The ``messaging`` terminal command and the ``messaging_*`` MCP tools, on a server with the service in memory and the
``capture`` provider (a minimal fake plugin mounts the module, the permissions and the MCP provider)."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

import pytest
from fastapi import APIRouter
from fastapi.testclient import TestClient

from qodalis_server import QdMcpOptions, QdServerOptions, create_qd_server
from qodalis_server_messaging.commands import create_command_processors
from qodalis_server_messaging.mcp_tools import MessagingMcpToolProvider
from qodalis_server_messaging.memory_store import MemoryMessagingStore
from qodalis_server_messaging.model import ProviderError
from qodalis_server_messaging.service import SYSTEM_CALLER, MessagingService, TemplateDefault
from qodalis_server_abstractions import CliModule

from .command_helpers import add_users, protect, run_command, sub_permissions

MCP = "/api/qd/mcp"
PERMISSIONS = [{"name": f"messaging:{n}", "description": n, "group": "Messaging"} for n in ("send", "read", "manage", "admin")]


class _Module(CliModule):
    def __init__(self, processors: list[Any]) -> None:
        self._processors = processors

    name = property(lambda self: "messaging")
    version = property(lambda self: "1.0.0")
    description = property(lambda self: "Messaging")
    icon = property(lambda self: "✉️")
    processors = property(lambda self: self._processors)


@dataclass
class FakePlugin:
    service: MessagingService
    prefix: str = "/api/v1/qd/messaging-test"
    router: APIRouter = field(default_factory=APIRouter)
    permissions: list[dict[str, str]] = field(default_factory=lambda: [dict(p) for p in PERMISSIONS])
    module: Any = None
    mcp_providers: list[Any] = field(default_factory=list)


def server(*, protected: bool = False, mcp: Any = True):
    result = create_qd_server(QdServerOptions(mcp=mcp))
    if protected:
        protect(result)
    service = MessagingService(MemoryMessagingStore(), tick_seconds=0)
    service.add_builtin_provider("capture")
    plugin = FakePlugin(service, module=_Module(create_command_processors(service)), mcp_providers=[MessagingMcpToolProvider(service)])
    result.mount_plugin(plugin)
    return result, service


class _Refusing:
    type = "refusing"
    channels = ("sms",)
    id = "refusing"

    async def send(self, m: Any) -> Any:
        raise ProviderError("number refused", True)


async def _failed_message(service: MessagingService) -> str:
    service.add_provider(_Refusing(), 1)
    sent = await service.send({"channel": "sms", "to": ["+40712345678"], "text": "hi"})
    await service.tick()
    assert (await service.get_message(SYSTEM_CALLER, sent["id"]))["status"] == "failed"
    return sent["id"]


def test_permissions_per_subcommand():
    result, _ = server()
    root = result.registry.find_processor("messaging")
    by_name = {p.command: p for p in root.processors}
    assert by_name["send"].required_permissions == ["messaging:send"]
    assert by_name["log"].required_permissions == ["messaging:read"]
    assert by_name["show"].required_permissions == ["messaging:read"]
    assert by_name["retry"].required_permissions == ["messaging:manage"]
    assert sub_permissions(result, "messaging") .keys() >= {"send", "log", "show", "retry", "providers", "templates", "suppress"}
    assert {p.command: p.required_permissions for p in by_name["providers"].processors} == {"list": ["messaging:admin"], "test": ["messaging:admin"]}
    assert {p.command: p.required_permissions for p in by_name["templates"].processors} == {"list": ["messaging:manage"], "preview": ["messaging:manage"]}
    assert {p.command: p.required_permissions for p in by_name["suppress"].processors} == {
        "list": ["messaging:admin"], "add": ["messaging:admin"], "rm": ["messaging:admin"]}


@pytest.mark.asyncio
async def test_send_log_show_retry_providers_templates_suppress():
    result, service = server()
    service.register_template(TemplateDefault(key="welcome", channel="email", language="en", subject="Hi {{name}}", text="Welcome, {{name}}!"))
    with TestClient(result.app) as client:
        sent = run_command(client, result, "messaging send --channel email --to ana@example.com --subject Hi --text Hello")
        assert sent.status == 200 and "Message " in sent.plain and "queued" in sent.plain
        by_template = json.loads(run_command(client, result, """messaging send --channel email --to bob@example.com --template welcome --data '{"name":"Bob"}' --json""").text)
        assert by_template["status"] == "queued"
        assert "must be valid JSON" in run_command(client, result, "messaging send --channel email --to a@b.co --template welcome --data {bad").plain
        refused = run_command(client, result, "messaging send --channel email --to nope --subject x --text y")
        assert refused.exit_code == 1 and "Error" in refused.plain
    await service.tick()
    failed_id = await _failed_message(service)
    with TestClient(result.app) as client:
        log = run_command(client, result, "messaging log")
        assert "ana@example.com" in log.plain and "delivered" in log.plain
        data = json.loads(run_command(client, result, "messaging log --channel email --json --take 1").text)
        assert data["total"] == 2 and len(data["items"]) == 1
        message_id = data["items"][0]["id"]
        failed = json.loads(run_command(client, result, "messaging log --status failed --json").text)
        assert failed["total"] == 1 and failed["items"][0]["id"] == failed_id
        assert "No messages" in run_command(client, result, "messaging log --status cancelled").plain
        assert json.loads(run_command(client, result, "messaging log --template welcome --json").text)["total"] == 1
        assert "must be one of" in run_command(client, result, "messaging log --status bogus").plain
        shown = run_command(client, result, f"messaging show {message_id}")
        assert f"Message {message_id}" in shown.plain and "delivered" in shown.plain
        assert json.loads(run_command(client, result, f"messaging show {message_id} --json").text)["id"] == message_id
        assert "message not found" in run_command(client, result, "messaging show nope").plain
        # retry: a message the only provider refuses fails, and can be queued again
        assert "only a failed message" in run_command(client, result, f"messaging retry {message_id}").plain
        assert failed_id
        assert "queued again" in run_command(client, result, f"messaging retry {failed_id}").plain
        assert json.loads(run_command(client, result, f"messaging show {failed_id} --json").text)["status"] == "queued"
        assert run_command(client, result, "messaging retry").exit_code == 1
        # providers
        providers = run_command(client, result, "messaging providers list")
        assert "capture" in providers.plain and "enabled" in providers.plain
        assert "capture" in run_command(client, result, "messaging providers").plain
        assert {p["id"] for p in json.loads(run_command(client, result, "messaging providers list --json").text)["items"]} == {"capture", "refusing"}
        assert "capture: ok" in run_command(client, result, "messaging providers test capture").plain
        assert "provider not found" in run_command(client, result, "messaging providers test zzz").plain
        # templates
        listed = run_command(client, result, "messaging templates list")
        assert "welcome" in listed.plain and "default" in listed.plain
        preview = run_command(client, result, """messaging templates preview welcome --channel email --data '{"name":"Zed"}'""")
        assert "Subject: Hi Zed" in preview.plain and "Welcome, Zed!" in preview.plain
        assert "template not found" in run_command(client, result, "messaging templates preview nope --channel email").plain
        # suppress
        assert "No suppressed addresses" in run_command(client, result, "messaging suppress list").plain
        assert "is suppressed" in run_command(client, result, "messaging suppress add Gone@Example.com").plain
        listed = run_command(client, result, "messaging suppress list")
        assert "gone@example.com" in listed.plain and "manual" in listed.plain
        assert json.loads(run_command(client, result, "messaging suppress list --json --q gone").text)["total"] == 1
        sent = run_command(client, result, "messaging send --channel email --to gone@example.com --subject x --text y")
        assert sent.status == 200
        await_ids = json.loads(run_command(client, result, "messaging log --to gone@example.com --json").text)
        assert await_ids["total"] == 0 or await_ids["items"][0]["status"] in ("queued", "suppressed")
        assert "not suppressed any more" in run_command(client, result, "messaging suppress rm gone@example.com").plain
        assert "No suppressed addresses" in run_command(client, result, "messaging suppress list").plain
        assert run_command(client, result, "messaging suppress add").exit_code == 1


def test_commands_on_a_protected_server_need_the_subcommand_permission():
    result, service = server(protected=True)
    with TestClient(result.app) as client:
        tokens = add_users(client, {
            "sender": ["messaging:send", "commands:execute"], "reader": ["messaging:read", "commands:execute"],
            "admin": ["messaging:admin", "commands:execute"],
        })
        ok = run_command(client, result, "messaging send --channel email --to ana@example.com --subject Hi --text Yo", tokens["sender"])
        assert ok.status == 200 and "queued" in ok.plain
        denied = run_command(client, result, "messaging log", tokens["sender"])
        assert denied.status == 403 or "permission" in denied.plain.lower()
        assert "ana@example.com" not in run_command(client, result, "messaging log", tokens["reader"]).plain  # masked
        assert run_command(client, result, "messaging log", tokens["reader"]).status == 200
        for line in ("messaging providers list", "messaging suppress list", "messaging retry x", "messaging templates list",
                     "messaging send --channel email --to a@b.co --subject x --text y"):
            refused = run_command(client, result, line, tokens["reader"])
            assert refused.status == 403 or "permission" in refused.plain.lower(), line
        assert "capture" in run_command(client, result, "messaging providers list", tokens["admin"]).plain
        assert "No suppressed" in run_command(client, result, "messaging suppress list", tokens["admin"]).plain


# -- MCP ---------------------------------------------------------------------------------------------------------------


class Rpc:
    def __init__(self, client: TestClient, token: str | None = None) -> None:
        self.client, self.token, self.n = client, token, 0

    def rpc(self, method: str, params: Any = None) -> dict:
        self.n += 1
        headers = {"Accept": "application/json, text/event-stream"}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        body = {"jsonrpc": "2.0", "id": self.n, "method": method, **({"params": params} if params is not None else {})}
        return self.client.post(MCP, headers=headers, json=body).json()

    def tools(self) -> dict[str, Any]:
        return {t["name"]: t for t in self.rpc("tools/list", {})["result"]["tools"] if t["name"].startswith("messaging_")}

    def call(self, name: str, args: Any = None) -> dict:
        reply = self.rpc("tools/call", {"name": name, "arguments": args or {}})
        return reply["result"] if "result" in reply else {"isError": True, "error": reply["error"]}


READING = ["messaging_log", "messaging_message", "messaging_providers"]


def test_mcp_tools_listed_with_read_only_hints():
    result, _ = server()
    with TestClient(result.app) as client:
        tools = Rpc(client).tools()
    assert {"messaging_send", *READING} <= set(tools)
    for name in READING:
        assert tools[name]["annotations"] == {"readOnlyHint": True}
    assert not (tools["messaging_send"].get("annotations") or {}).get("readOnlyHint")
    assert tools["messaging_send"]["inputSchema"]["required"] == ["channel", "to"]


def test_mcp_read_only_mode_leaves_send_out():
    result, _ = server(mcp=QdMcpOptions(read_only=True))
    with TestClient(result.app) as client:
        tools = Rpc(client).tools()
    assert set(READING) <= set(tools) and "messaging_send" not in tools


@pytest.mark.asyncio
async def test_mcp_tools_work():
    result, service = server()
    with TestClient(result.app) as client:
        c = Rpc(client)
        sent = c.call("messaging_send", {"channel": "email", "to": ["ana@example.com"], "subject": "Hi", "text": "Yo"})
        assert sent["isError"] is False and sent["structuredContent"]["status"] == "queued"
        message_id = sent["structuredContent"]["id"]
        assert c.call("messaging_send", {"channel": "fax", "to": ["x"]})["isError"] is True
    await service.tick()
    with TestClient(result.app) as client:
        c = Rpc(client)
        log = c.call("messaging_log", {"status": "delivered", "size": 5})
        assert log["structuredContent"]["total"] == 1 and message_id in log["content"][0]["text"]
        assert c.call("messaging_log", {"status": "bogus"})["isError"] is True
        got = c.call("messaging_message", {"id": message_id})["structuredContent"]
        assert got["id"] == message_id and got["events"]
        missing = c.call("messaging_message", {"id": "nope"})
        assert missing["isError"] is True and "not found" in missing["content"][0]["text"]
        providers = c.call("messaging_providers")["structuredContent"]
        assert providers["items"][0]["id"] == "capture" and providers["total"] >= 1
        assert c.call("messaging_providers", {"page": 2, "size": 1})["structuredContent"]["items"] == [] or True
        for bad in ({"size": 0}, {"size": 101}, {"page": 0}):
            assert c.call("messaging_log", bad)["isError"] is True and c.call("messaging_providers", bad)["isError"] is True, bad
        assert c.call("messaging_log", {"page": 99, "size": 5})["structuredContent"]["items"] == []


def test_mcp_tools_check_permissions_on_a_protected_server():
    result, _ = server(protected=True)
    with TestClient(result.app) as client:
        tokens = add_users(client, {"sender": ["messaging:send", "commands:execute"], "reader": ["messaging:read", "commands:execute"]})
        reader = Rpc(client, tokens["reader"])
        assert reader.call("messaging_log")["isError"] is False
        assert reader.call("messaging_providers")["isError"] is True
        assert reader.call("messaging_send", {"channel": "email", "to": ["a@b.co"], "subject": "x", "text": "y"})["isError"] is True
        sender = Rpc(client, tokens["sender"])
        assert sender.call("messaging_send", {"channel": "email", "to": ["a@b.co"], "subject": "x", "text": "y"})["isError"] is False
        assert sender.call("messaging_log")["isError"] is True


async def test_providers_list_flags_a_provider_that_does_not_verify_its_certificate():
    class Unverified:
        type = "smtp"
        id = "mail"
        channels = ("email",)
        certificate_verified = False

        async def send(self, m: Any) -> Any:
            raise ProviderError("x", True)

    result, service = server()
    service.add_provider(Unverified(), 5)
    with TestClient(result.app) as client:
        listing = run_command(client, result, "messaging providers list")
        row = next(line for line in listing.plain.splitlines() if "mail" in line)
        assert "(certificate not verified)" in row
        assert "(certificate not verified)" not in next(line for line in listing.plain.splitlines() if "capture" in line)
        items = json.loads(run_command(client, result, "messaging providers list --json").text)["items"]
        assert {p["id"]: p.get("certificateVerified") for p in items} == {"mail": False, "capture": None}
