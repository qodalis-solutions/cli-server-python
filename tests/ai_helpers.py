"""A harness for the turn tests of the AI assistant: a real ``create_qd_server`` (its tool service), a scripted model provider and fake tools: t_read (read),
t_change (change, with a preview), t_flex (class depends on its arguments), t_wide, t_utf8, t_delete (destructive), t_big (10 MB), t_secret (a registered
secret), t_slow (waits for its signal), t_audited, plugins_settings_set and the shell tools (never run for real), and ``extra_tools`` fillers for the lists
past 40 tools.  Ported from Node ``ai-test-helpers.ts``."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from typing import Any, Callable, Optional

from qodalis_server import QdServerOptions, create_qd_server, get_qd_caller
from qodalis_server.mcp import McpTool, McpToolResult, object_schema
from qodalis_server.tools import QD_TOOLS_SERVICE
from qodalis_server_abstractions import QdResolvedConnection, get_qd_tool_origin, register_secret_redaction

from qodalis_server_ai.completion import AiCompletion
from qodalis_server_ai.identity import AiIdentity
from qodalis_server_ai.lease import AiLease
from qodalis_server_ai.memory_store import MemoryAiStore
from qodalis_server_ai.model import AiProviderError
from qodalis_server_ai.providers import AiProviders
from qodalis_server_ai.service import AiService
from qodalis_server_ai.testing import scripted_provider
from qodalis_server_ai.tools_adapter import AiToolsAdapter
from qodalis_server_ai.turn import AiTurnDeps, AiTurnRunner

#: A value that is registered as a secret: it must never reach a provider, a message or an event.
SECRET_VALUE = "sk-test-0123456789-secret"

DEFAULT_SETTINGS: dict[str, Any] = {
    "model": "test-model", "models": [], "instructions": "",
    # The bare server has dozens of tools of its own: the tests see the fakes only
    "tools": ["t_*", "shell_*", "plugins_settings_set", "f_*", "server_info"], "exclude": [], "alwaysAsk": [], "shell": False, "maxSteps": 25,
    "dailyTokensPerUser": 2_000_000, "monthlyTokens": 0,
}
CONNECTION = QdResolvedConnection(name="main", type="ai-test", kind="ai", settings={})
ANN = {"userId": "u1", "userName": "Ann", "permissions": ["*"]}


class TestBus:
    """An event bus of one process that several runners share: what a published event is to every copy of a server."""

    __test__ = False

    class _Event:
        def __init__(self, data: dict[str, Any]) -> None:
            self.data = data

    def __init__(self) -> None:
        self.subscribers: list[tuple[str, Callable[[Any], Any]]] = []
        self.published: list[tuple[str, dict[str, Any]]] = []

    async def publish(self, type_: str, data: Optional[dict[str, Any]] = None) -> None:
        self.published.append((type_, data or {}))
        for pattern, handler in list(self.subscribers):
            if pattern in (type_, "*"):
                result = handler(TestBus._Event(data or {}))
                if asyncio.iscoroutine(result):
                    await result

    def subscribe(self, pattern: str, handler: Callable[[Any], Any], _options: Any = None) -> Callable[[], None]:
        entry = (pattern, handler)
        self.subscribers.append(entry)
        return lambda: self.subscribers.remove(entry) if entry in self.subscribers else None


class ToolLog:
    """What the fake tools saw."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.slow_started = asyncio.Event()

    def named(self, tool: str) -> list[dict[str, Any]]:
        return [c for c in self.calls if c["tool"] == tool]


def _text(value: str) -> McpToolResult:
    return McpToolResult(text=value)


def fake_tools(log: ToolLog, audit: Optional[Callable[[dict[str, Any]], Any]] = None) -> list[McpTool]:
    def tool(name: str, description: str, properties: dict[str, Any], required: list[str], run: Callable[..., Any], **init: Any) -> McpTool:
        async def call(args: dict[str, Any], ctx: Any) -> McpToolResult:
            caller = get_qd_caller()
            log.calls.append({"tool": name, "args": args, "origin": (lambda o: {"kind": o.kind, "id": o.id} if o else None)(get_qd_tool_origin()), "signal": ctx.signal, "hasCaller": caller is not None})
            return await run(args, ctx)

        return McpTool(name=name, description=description, input_schema=object_schema(properties, required), call=call, **init)

    async def read(a: dict[str, Any], _c: Any) -> McpToolResult:
        return _text(f"read:{a.get('q', '')}")

    async def fail(a: dict[str, Any], _c: Any) -> McpToolResult:
        return McpToolResult(text=f"failed:{a.get('q', '')}", is_error=True)

    async def change(a: dict[str, Any], _c: Any) -> McpToolResult:
        return _text(f"changed:{a['v']}")

    async def change_preview(a: dict[str, Any], _c: Any) -> dict[str, Any]:
        return {"blocks": [{"type": "text", "value": f"Will set {a['v']}"}]}

    async def flex(a: dict[str, Any], _c: Any) -> McpToolResult:
        return _text(f"flex:{a['mode']}")

    async def wide(_a: Any, _c: Any) -> McpToolResult:
        return McpToolResult(text="x" * 600_000, blocks=[{"type": "text", "value": "y" * 600_000}])

    async def utf8(_a: Any, _c: Any) -> McpToolResult:
        return _text("é" * 700_000)

    async def delete(a: dict[str, Any], _c: Any) -> McpToolResult:
        return _text(f"deleted:{a['id']}")

    async def big(_a: Any, _c: Any) -> McpToolResult:
        return _text("b" * 10_000_000)

    async def secret(_a: Any, _c: Any) -> McpToolResult:
        return _text(f"the key is {SECRET_VALUE}")

    async def slow(_a: Any, ctx: Any) -> McpToolResult:
        log.slow_started.set()
        await ctx.signal.wait()
        return McpToolResult(text="aborted", is_error=True)

    async def audited(a: dict[str, Any], _c: Any) -> McpToolResult:
        if audit is not None:
            await audit({"event": "t_audited", "username": "x", "details": a["v"]})
        return _text(f"audited:{a['v']}")

    async def settings_set(_a: Any, _c: Any) -> McpToolResult:
        return _text("set")

    async def shell_run(_a: Any, _c: Any) -> McpToolResult:
        return _text("ran")

    async def shell_read(_a: Any, _c: Any) -> McpToolResult:
        return _text("output")

    return [
        tool("t_read", "Reads a thing", {"q": {"type": "string"}}, [], read, annotations={"readOnlyHint": True}),
        tool("t_fail", "Reads a thing and fails", {"q": {"type": "string"}, "nested": {"type": "object"}}, [], fail, annotations={"readOnlyHint": True}),
        tool("t_change", "Changes a thing", {"v": {"type": "string"}, "note": {"type": "string"}, "nested": {"type": "object"}}, ["v"], change, annotations={}, preview=change_preview),
        tool("t_flex", "A call whose class depends on its arguments", {"mode": {"type": "string"}}, ["mode"], flex, classify=lambda a, _c: "destructive" if a.get("mode") == "delete" else "change"),
        tool("t_wide", "Returns long text and long blocks", {}, [], wide, annotations={"readOnlyHint": True}),
        tool("t_utf8", "Returns long multi-byte text", {}, [], utf8, annotations={"readOnlyHint": True}),
        tool("t_delete", "Deletes a thing", {"id": {"type": "string"}}, ["id"], delete, annotations={"destructiveHint": True}),
        tool("t_big", "Returns a very long text", {}, [], big, annotations={"readOnlyHint": True}),
        tool("t_secret", "Returns a secret", {}, [], secret, annotations={"readOnlyHint": True}),
        tool("t_slow", "Waits until it is stopped", {}, [], slow, annotations={"readOnlyHint": True}),
        tool("t_audited", "Changes a thing and writes its own audit entry", {"v": {"type": "string"}}, ["v"], audited, annotations={}),
        tool("plugins_settings_set", "Changes the settings of a plugin", {"plugin": {"type": "string"}, "changes": {"type": "object"}}, ["plugin", "changes"], settings_set, annotations={}),
        tool("shell_run", "Runs a command", {"command": {"type": "string"}}, ["command"], shell_run, annotations={"destructiveHint": True}),
        tool("shell_read", "Reads shell output", {}, [], shell_read, annotations={"readOnlyHint": True}),
    ]


def filler_tools(count: int) -> list[McpTool]:
    out = []
    for i in range(count):
        name = f"f_{i + 1:02d}"

        async def call(_a: Any, _c: Any, name: str = name) -> McpToolResult:
            return _text(f"{name} ran")

        out.append(McpTool(name=name, description="Reports the lunar phase" if name == "f_30" else f"Filler tool {i + 1}", input_schema=object_schema({}, []), call=call, annotations={"readOnlyHint": True}))
    return out


class FakeToolProvider:
    def __init__(self, name: str, tools: list[McpTool]) -> None:
        self.name = name
        self._tools = tools

    def get_tools(self, context: Any) -> list[McpTool]:
        return self._tools


def custom_provider(chat: Callable[..., Any]) -> Any:
    """A provider for the tests that need more than a script: ``chat(request, connection, signal)`` is the test's async generator."""
    class Custom:
        type = "test"
        title = "Custom test provider"
        connection_type = "ai-test"

        def __init__(self) -> None:
            self.requests: list[Any] = []

        async def models(self, connection: Any) -> list[Any]:
            return []

        def chat(self, request: Any, connection: Any, signal: Any) -> Any:
            self.requests.append(request)
            return chat(request, connection, signal)

    return Custom()


class Harness:
    def __init__(self, **o: Any) -> None:
        self.log = ToolLog()
        register_secret_redaction(SECRET_VALUE)
        self.cli = create_qd_server(QdServerOptions(allow_anonymous_admin=True))
        self.cli.mcp.add_provider(FakeToolProvider("fake", fake_tools(self.log)))
        if o.get("extra_tools"):
            self.cli.mcp.add_provider(FakeToolProvider("filler", filler_tools(o["extra_tools"])))
        for extra in o.get("extra_providers") or []:
            self.cli.mcp.add_provider(extra)
        real = self.cli.builder.plugin_services.get(QD_TOOLS_SERVICE)
        self.tools = o["wrap_tools"](AiToolsAdapter(real)) if o.get("wrap_tools") else AiToolsAdapter(real)
        self.provider = o.get("provider") or scripted_provider(o.get("script") or [])
        self.providers = AiProviders()
        self.providers.register(self.provider)
        self.store = o.get("store") or MemoryAiStore()
        now = o.get("now") or (lambda: datetime.now(timezone.utc))
        lease_options = o.get("lease")
        self.lease = AiLease(store=self.store, now=now, owner_id=lease_options.get("ownerId"), retention_days=lambda: lease_options.get("retentionDays", 0)) if lease_options is not None else None
        self.settings = {**DEFAULT_SETTINGS, **(o.get("settings") or {})}
        retry = o.get("retry_delay_ms") or (lambda _attempt, _error: 0)
        # The model calls without tools (title, summary, `complete`): only when asked, as in Node's `completion: true`
        self.completion = AiCompletion(store=self.store, providers=self.providers, settings=lambda: self.settings, connection=lambda: CONNECTION, now=o.get("now"), retry_delay_ms=retry) if o.get("completion") else None
        self.service = AiService(self.providers)
        if self.completion is not None:
            self.service.bind(self.completion)
        self.runner = AiTurnRunner(AiTurnDeps(
            store=self.store, tools=self.tools, providers=self.providers, settings=lambda: self.settings, connection=lambda: CONNECTION, retry_delay_ms=retry, now=o.get("now"),
            idle_timeout_ms=o.get("idle_timeout_ms"), guide=o.get("guide"), audit=o.get("audit"), logger=o.get("logger"), identity=o.get("identity"), lease=self.lease,
            bus=o.get("bus"), shell=o.get("shell"), shutdown_grace_ms=o.get("shutdown_grace_ms"), completion=self.completion))
        self.caller: dict[str, Any] = o.get("caller") or dict(ANN)
        self._counter = 0

    async def conversation(self, **over: Any) -> dict[str, Any]:
        now = datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
        self._counter += 1
        c = {"id": f"conv-{self._counter}", "userId": self.caller["userId"], "userName": self.caller["userName"], "title": "", "status": "idle", "auth": {}, "providerType": "test",
             "model": "test-model", "grants": [], "loadedTools": [], "lastSeq": 0, "tokens": {"input": 0, "output": 0, "cacheRead": 0, "cacheWrite": 0}, "createdAt": now, "updatedAt": now, **over}
        await self.store.conversations.create(c)
        return c

    async def events(self, conversation_id: str) -> list[dict[str, Any]]:
        return await self.store.events.after(conversation_id, 0, 10_000)

    async def types(self, conversation_id: str) -> list[str]:
        return [e["type"] for e in await self.events(conversation_id)]

    async def done_of(self, conversation_id: str) -> dict[str, Any]:
        return next(e["data"] for e in reversed(await self.events(conversation_id)) if e["type"] == "done")

    async def messages(self, conversation_id: str) -> list[dict[str, Any]]:
        return await self.store.messages.all(conversation_id)

    async def approval_of(self, conversation_id: str, call_id: str) -> Optional[dict[str, Any]]:
        return next((a for a in await self.store.approvals.list(conversation_id) if a["callId"] == call_id), None)

    def usage_rows(self) -> list[dict[str, Any]]:
        return list(self.store.rows)  # type: ignore[attr-defined]

    async def dispose(self) -> None:
        await self.runner.dispose()
        if self.lease is not None:
            self.lease.dispose()


def step_from_vector(step: Any) -> Any:
    """A script step from the vectors file: an event list, or ``{"throw": <provider error code>}``."""
    return step if isinstance(step, list) else AiProviderError(step["throw"], f"scripted {step['throw']}")


# ---- small builders the tests share ---------------------------------------------------------------------------------------------------------------

END_STOP = {"type": "end", "reason": "stop"}
END_CALLS = {"type": "end", "reason": "tool-calls"}


def call(call_id: str, name: str, args: Any = None) -> dict[str, Any]:
    return {"type": "tool-call", "callId": call_id, "name": name, "args": {} if args is None else args}


def text(delta: str) -> dict[str, Any]:
    return {"type": "text", "delta": delta}


def message(value: str) -> dict[str, Any]:
    return {"text": value}


async def failure(coro: Any) -> Any:
    """The ``AiError`` a call raises."""
    from qodalis_server_ai.turn import AiError

    try:
        await coro
    except AiError as error:
        return error
    raise AssertionError("expected an AiError")


async def tool_results(h: "Harness", conversation_id: str) -> list[dict[str, Any]]:
    return [m["result"] for m in await h.messages(conversation_id) if m["role"] == "tool"]


def sentences() -> dict[str, str]:
    import json
    import os

    with open(os.path.join(os.path.dirname(__file__), "fixtures", "2026-12-30-ai-assistant-vectors.json"), encoding="utf-8") as f:
        return json.load(f)["turns"]["sentences"]
