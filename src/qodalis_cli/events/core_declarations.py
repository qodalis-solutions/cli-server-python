"""The events the server itself publishes (the catalog's ``core`` source)."""

from __future__ import annotations

from qodalis_cli_server_abstractions import CliEventDeclaration

CORE_EVENT_DECLARATIONS: tuple[CliEventDeclaration, ...] = (
    CliEventDeclaration(
        "command:executed", "A command ran through /execute, /execute/stream or an MCP command tool", "Commands",
        "audit:read", sample={"command": "echo", "success": True, "durationMs": 12, "userId": "u1"},
    ),
    CliEventDeclaration(
        "fs:changed", "A file or folder changed through the filesystem API or MCP", "Files", "files:read",
        sample={"action": "upload", "path": "/docs/a.txt"},
    ),
    CliEventDeclaration(
        "config:changed", "A setting changed (API, config command or MCP)", "Config", "config:read",
        sample={"provider": "server", "section": "general", "keys": ["name"], "version": 3, "requiresRestart": False},
    ),
    CliEventDeclaration(
        "notification:changed", "A system notification was added, changed, read, dismissed or resolved", "Server", None,
        sample={"action": "created", "id": "n_1", "key": "restart-required"},
    ),
    CliEventDeclaration(
        "server:restart-required", "A change needs a restart of the server to take effect", "Server", "admin:access",
        sample={"pending": []},
    ),
    CliEventDeclaration(
        "server:restarting", "The server accepted a restart and is shutting down gracefully", "Server", "admin:access",
        sample={"by": "root", "pending": [], "mode": "supervised", "reason": "Applying a new CORS mode"},
    ),
)
