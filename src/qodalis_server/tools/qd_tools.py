"""``QdTools``: the tool service (plugin service ``tools``).

One place that lists, checks, classifies, previews and calls the tools of every MCP tool provider, as a given caller.  The MCP endpoint
keeps only JSON-RPC and its own filters (``tools``, ``exclude``, ``read_only``, the bearer token) and runs the tool through this service;
the assistant uses the public methods.  It works with the endpoint switched off.

A caller is a :class:`~qodalis_server_abstractions.QdCaller`, or ``None`` on a server without an auth provider (no identity, every tool
visible) and for a caller who is not signed in on an open server: tools are then called with no caller, never with a made-up one.
"""

from __future__ import annotations

import contextlib
import dataclasses
import inspect
import logging
from dataclasses import dataclass
from typing import Any, Callable

from qodalis_server_abstractions.qd_caller import QdCaller, QdToolOrigin, is_flow_caller, mark_flow_caller, qd_tool_origin

from ..mcp.core import (
    McpCallContext,
    McpTool,
    McpToolRegistry,
    McpToolResult,
    QdToolClass,
    validate_arguments,
)
from ..services.cli_command_executor_service import executing_as, request_origin
from qodalis_server_abstractions.config import has_qd_permission

from ..services.cli_plugin_command_executor import auth_of

logger = logging.getLogger(__name__)

#: The plugin service name of the tool service.
QD_TOOLS_SERVICE = "tools"


class QdToolNotFoundError(Exception):
    """A tool the caller may not use (or that does not exist)."""

    def __init__(self, tool_name: str) -> None:
        super().__init__(f"Unknown tool: {tool_name}")
        self.tool_name = tool_name


@dataclass(frozen=True)
class QdToolInfo:
    """A tool as a caller may see it."""

    name: str
    description: str
    input_schema: dict[str, Any]
    required_permissions: list[str]
    annotations: dict[str, Any] | None
    #: The name of the provider that supplies the tool.
    provider: str
    has_preview: bool


def class_of_annotations(tool: McpTool) -> QdToolClass:
    annotations = tool.annotations or {}
    if annotations.get("destructiveHint") is True:
        return "destructive"
    if annotations.get("readOnlyHint") is True:
        return "read"
    return "change"


class QdTools:
    """The tools a caller may use, in process."""

    def __init__(self, registry: McpToolRegistry, is_protected: Callable[[], bool]) -> None:
        self._registry = registry
        self._is_protected = is_protected

    # -- what a caller sees ------------------------------------------------

    async def _visible(self, caller: QdCaller | None) -> list[tuple[McpTool, str]]:
        entries = await self._registry.entries()
        if not self._is_protected():
            return entries
        if caller is None:
            return []
        return [(t, p) for t, p in entries if all(has_qd_permission(caller.permissions, perm) for perm in t.required_permissions)]

    async def _find(self, caller: QdCaller | None, name: str) -> McpTool:
        for tool, _ in await self._visible(caller):
            if tool.name == name:
                return tool
        raise QdToolNotFoundError(name)

    @staticmethod
    def _info(tool: McpTool, provider: str) -> QdToolInfo:
        return QdToolInfo(
            name=tool.name,
            description=tool.description,
            input_schema=tool.input_schema,
            required_permissions=list(tool.required_permissions),
            annotations=dict(tool.annotations) if tool.annotations else None,
            provider=provider,
            has_preview=callable(tool.preview),
        )

    def _context(self, caller: QdCaller | None, signal: Any = None, request: Any = None) -> McpCallContext:
        return McpCallContext(auth=auth_of(caller) if caller is not None else None, request=request, signal=signal)

    # -- the public service ------------------------------------------------

    async def list(self, caller: QdCaller | None, *, read_only: bool = False) -> list[QdToolInfo]:
        """The tools the caller may use (permission-filtered), in provider order."""
        return [
            self._info(t, p)
            for t, p in await self._visible(caller)
            if not read_only or (t.annotations or {}).get("readOnlyHint") is True
        ]

    async def get(self, caller: QdCaller | None, name: str) -> QdToolInfo | None:
        for tool, provider in await self._visible(caller):
            if tool.name == name:
                return self._info(tool, provider)
        return None

    async def classify(self, caller: QdCaller | None, name: str, args: dict[str, Any]) -> QdToolClass:
        """``read``, ``change`` or ``destructive``: the tool's own ``classify`` (it may depend on the arguments, and may be async), else its annotations."""
        tool = await self._find(caller, name)
        with self._running_as(caller, None):
            return await self.class_of(tool, args, self._context(caller))

    @staticmethod
    async def class_of(tool: McpTool, args: dict[str, Any], context: McpCallContext) -> QdToolClass:
        if tool.classify is not None:
            result = tool.classify(args, context)
            return await result if inspect.isawaitable(result) else result
        return class_of_annotations(tool)

    async def validate(self, caller: QdCaller | None, name: str, args: dict[str, Any]) -> str | None:
        """Why the arguments do not fit the tool's schema (the check ``call`` makes), or ``None`` when they do."""
        tool = await self._find(caller, name)
        return validate_arguments(args, tool.input_schema)

    async def preview(self, caller: QdCaller | None, name: str, args: dict[str, Any], signal: Any = None) -> dict[str, Any] | None:
        """A dry run as output blocks (``{"blocks": [...]}``); ``None`` when the tool has no preview.  It never calls the tool."""
        tool = await self._find(caller, name)
        if tool.preview is None:
            return None
        with self._running_as(caller, None):
            return await tool.preview(args, self._context(caller, signal))

    async def call(
        self,
        caller: QdCaller | None,
        name: str,
        args: dict[str, Any],
        *,
        signal: Any = None,
        origin: QdToolOrigin | None = None,
        request: Any = None,
    ) -> McpToolResult:
        """Runs the tool as the caller; a bad argument or an exception is an ``is_error`` result."""
        tool = await self._find(caller, name)
        invalid = validate_arguments(args, tool.input_schema)
        if invalid:
            return McpToolResult.error(f"Invalid arguments for tool {name}: {invalid}")
        as_caller = caller
        if caller is not None and origin is not None:
            # The tool runs as a copy of the caller that carries the origin (a flow caller stays one)
            as_caller = dataclasses.replace(caller, origin=origin)
            if is_flow_caller(caller):
                mark_flow_caller(as_caller)
        return await self.run_tool(tool, args, self._context(as_caller, signal, request), origin=origin, as_caller=as_caller)

    # -- running a tool ----------------------------------------------------

    def _running_as(self, caller: QdCaller | None, origin: QdToolOrigin | None) -> Any:
        """The ambient state of a running tool: the caller (``get_qd_caller()``) and the origin (``get_qd_tool_origin()``)."""
        stack = contextlib.ExitStack()
        stack.enter_context(executing_as(auth_of(caller) if caller is not None else None))
        stack.enter_context(qd_tool_origin(origin if origin is not None else (caller.origin if caller is not None else None)))
        return stack

    async def run_tool(
        self, tool: McpTool, args: dict[str, Any], context: McpCallContext, *, origin: QdToolOrigin | None = None, as_caller: QdCaller | None = None,
    ) -> McpToolResult:
        """Runs one tool with its context (arguments are already checked); an exception is an ``is_error`` result.  The MCP endpoint calls it
        with the HTTP request's auth context, the public :meth:`call` with the caller's."""
        with contextlib.ExitStack() as stack:
            stack.enter_context(executing_as(context.auth, request_origin(context.request) if context.request is not None else None))
            ambient = origin if origin is not None else (as_caller.origin if as_caller is not None else None)
            stack.enter_context(qd_tool_origin(ambient))
            try:
                return await tool.call(args, context)
            except Exception as exc:  # noqa: BLE001 - reported as a tool error
                logger.error("tool %s failed: %s", tool.name, exc, exc_info=True)
                return McpToolResult.error(f"Error: {exc}")
