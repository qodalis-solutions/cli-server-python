"""A lookup of a tool by name lists every tool (so a tool added or removed at runtime is always seen), which is only cheap while it does not
write a log line per collision and while the servers that came before it left nothing on the root logger.

These tests count records and handlers, never seconds."""

from __future__ import annotations

import gc
import logging
from typing import Any

import pytest

from qodalis_server import QdServerOptions, create_qd_server
from qodalis_server.mcp.core import McpTool, McpToolRegistry, McpToolResult
from qodalis_server.services.qd_log_socket_manager import WebSocketLogHandler
from qodalis_server.tools.qd_tools import QD_TOOLS_SERVICE, QdToolNotFoundError, QdTools


async def _noop(arguments: dict[str, Any], context: Any) -> McpToolResult:
    return McpToolResult(text="ok")


def _tool(name: str) -> McpTool:
    return McpTool(name=name, description=name, input_schema={"type": "object", "properties": {}, "required": [], "additionalProperties": False}, call=_noop, annotations={"readOnlyHint": True})


class _Provider:
    def __init__(self, name: str, names: list[str]) -> None:
        self.name = name
        self.names = names
        self.calls = 0

    def get_tools(self, context: Any) -> list[McpTool]:
        self.calls += 1
        return [_tool(n) for n in self.names]


@pytest.mark.asyncio
async def test_a_tool_added_after_the_first_lookup_is_found_and_a_removed_one_is_gone() -> None:
    registry = McpToolRegistry()
    provider = _Provider("first", ["alpha"])
    registry.add_provider(provider)
    tools = QdTools(registry, lambda: False)
    assert await tools.classify(None, "alpha", {}) == "read"
    with pytest.raises(QdToolNotFoundError):
        await tools.classify(None, "beta", {})

    provider.names = ["alpha", "beta"]  # a plugin mounted later, a custom flow action
    assert await tools.classify(None, "beta", {}) == "read"
    registry.add_provider(_Provider("second", ["gamma"]))
    assert (await tools.get(None, "gamma")).provider == "second"

    provider.names = ["beta"]
    assert await tools.get(None, "alpha") is None


@pytest.mark.asyncio
async def test_the_first_provider_wins_a_collision_and_it_is_logged_once_not_per_lookup(caplog: pytest.LogCaptureFixture) -> None:
    registry = McpToolRegistry()
    registry.add_provider(_Provider("first", ["same"]))
    registry.add_provider(_Provider("second", ["same", "other"]))
    tools = QdTools(registry, lambda: False)
    with caplog.at_level(logging.WARNING, logger="qodalis_server"):
        for _ in range(25):
            assert (await tools.get(None, "same")).provider == "first"
    assert len([r for r in caplog.records if "collision" in r.getMessage()]) == 1


def test_command_tool_collisions_are_logged_once_per_listing_source(caplog: pytest.LogCaptureFixture) -> None:
    from types import SimpleNamespace

    from qodalis_server.mcp.commands import CommandsMcpToolProvider

    def command(name: str, children: list[Any] | None = None) -> Any:
        return SimpleNamespace(command=name, description=name, processors=children or [], parameters=[], required_permissions=[], value_required=None, read_only=None, destructive=None)

    # ``a b`` and the command ``a_b`` name the same tool
    class Registry:
        processors = [command("a", [command("b")]), command("a_b")]

    provider = CommandsMcpToolProvider(Registry(), None)  # type: ignore[arg-type]
    with caplog.at_level(logging.WARNING, logger="qodalis_server"):
        names = [[t.name for t in provider.get_tools(None)] for _ in range(10)]  # type: ignore[arg-type]
    assert all(n == names[0] for n in names)
    assert len([r for r in caplog.records if "collision" in r.getMessage()]) <= 1


def test_servers_that_were_dropped_without_their_lifespan_leave_no_log_handler_behind() -> None:
    root = logging.getLogger()
    gc.collect()
    before = len([h for h in root.handlers if isinstance(h, WebSocketLogHandler)])
    for _ in range(5):
        create_qd_server(QdServerOptions())
    assert len([h for h in root.handlers if isinstance(h, WebSocketLogHandler)]) >= before + 5  # alive while their servers are
    gc.collect()
    for _ in range(10):  # logging walks the handler list while they remove themselves, so one record may leave a neighbour for the next
        logging.getLogger("qodalis_server.test").warning("a record makes the orphans take themselves off")
    assert len([h for h in root.handlers if isinstance(h, WebSocketLogHandler)]) <= before


def _legacy_remove_handler(self: logging.Logger, hdlr: logging.Handler) -> None:
    """``Logger.removeHandler`` of Python before gh-79366: it removes from the list ``callHandlers`` is iterating."""
    with logging._lock:  # type: ignore[attr-defined]
        if hdlr in self.handlers:
            self.handlers.remove(hdlr)


class _Collect(logging.Handler):
    def __init__(self) -> None:
        super().__init__()
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)


def test_a_handler_whose_owner_is_gone_does_not_hide_the_record_from_the_next_handler(monkeypatch: pytest.MonkeyPatch) -> None:
    from qodalis_server.services.qd_log_socket_manager import QdLogSocketManager

    monkeypatch.setattr(logging.Logger, "removeHandler", _legacy_remove_handler)  # what Python 3.10 to 3.12 do
    root = logging.getLogger()
    manager = QdLogSocketManager()
    dead = WebSocketLogHandler(manager)
    del manager
    gc.collect()
    assert dead.manager is None
    after = _Collect()
    root.addHandler(dead)
    root.addHandler(after)
    previous_level = root.level
    root.setLevel(logging.INFO)
    try:
        logging.getLogger("qodalis_server.test").warning("the handler after the dead one must see this")
    finally:
        root.setLevel(previous_level)
        root.removeHandler(after)
        root.removeHandler(dead)
    assert dead not in root.handlers
    assert [r.getMessage() for r in after.records] == ["the handler after the dead one must see this"]


def test_a_ring_buffer_handler_whose_buffer_is_gone_does_not_hide_the_record_from_the_next_handler(monkeypatch: pytest.MonkeyPatch) -> None:
    from qodalis_server_admin.services.log_ring_buffer import LogRingBuffer, _RingBufferHandler

    monkeypatch.setattr(logging.Logger, "removeHandler", _legacy_remove_handler)
    root = logging.getLogger()
    ring = LogRingBuffer()
    dead = _RingBufferHandler(ring)
    del ring
    gc.collect()
    after = _Collect()
    root.addHandler(dead)
    root.addHandler(after)
    previous_level = root.level
    root.setLevel(logging.INFO)
    try:
        logging.getLogger("qodalis_server.test").warning("seen by the next handler")
    finally:
        root.setLevel(previous_level)
        root.removeHandler(after)
        root.removeHandler(dead)
    assert dead not in root.handlers
    assert len(after.records) == 1
