"""MCP endpoint — the whole server (commands, filesystem, data explorer,
jobs and plugin tools) as MCP tools at ``POST /api/qcli/mcp``."""

from .config_tools import ConfigMcpToolProvider
from .commands import CommandsMcpToolProvider, command_tool_name, render_outputs
from .core import (
    CliMcpOptions,
    IMcpToolProvider,
    McpCallContext,
    McpTool,
    McpToolRegistry,
    McpToolResult,
    object_schema,
    resolve_mcp_options,
    validate_arguments,
)
from .endpoint import MCP_PATH, SUPPORTED_PROTOCOL_VERSIONS, McpGateMiddleware, create_mcp_router
from .features import (
    FilesystemMcpToolProvider,
    ServerInfoMcpToolProvider,
)

__all__ = [
    "CliMcpOptions",
    "CommandsMcpToolProvider",
    "ConfigMcpToolProvider",
    "DataExplorerMcpToolProvider",
    "FilesystemMcpToolProvider",
    "IMcpToolProvider",
    "MCP_PATH",
    "McpCallContext",
    "McpGateMiddleware",
    "McpTool",
    "McpToolRegistry",
    "McpToolResult",
    "SUPPORTED_PROTOCOL_VERSIONS",
    "ServerInfoMcpToolProvider",
    "command_tool_name",
    "create_mcp_router",
    "object_schema",
    "render_outputs",
    "resolve_mcp_options",
    "validate_arguments",
]


def __getattr__(name: str):  # the data explorer package is optional: its provider loads on first use
    if name == "DataExplorerMcpToolProvider":
        from .data_explorer_tools import DataExplorerMcpToolProvider

        return DataExplorerMcpToolProvider
    raise AttributeError(name)
