"""Commands for plugins: a plugin that acts for a user (a flow, a scheduled job) runs terminal commands as that caller."""

from __future__ import annotations

import asyncio
from typing import Any, Optional, Protocol, Sequence, runtime_checkable

from .qd_caller import QdCaller
from .config.config_types import has_qd_permission

#: The plugin service name of the executor (``builder.plugin_services``), present before any plugin mounts.
COMMANDS_EXECUTOR_SERVICE = "commands.executor"


@runtime_checkable
class ICliPluginCommandExecutor(Protocol):
    """Runs terminal commands for a plugin as a given caller."""

    async def execute(
        self, raw_command: str, caller: QdCaller, cancellation_event: Optional[asyncio.Event] = None,
    ) -> Any:
        """Runs a raw command line (``echo hello --flag``) as ``caller``, who is also the ambient caller (``get_qd_caller()``)
        while it runs.  Answers exit code 1 and the text ``permission_denied: <missing, comma separated>`` without running
        anything when the caller lacks a permission, and exit code 1 for an unknown or blocked command.  The answer is a
        ``CliServerResponse`` (``exit_code``, ``outputs``)."""
        ...

    def required_permissions(self, raw_command: str) -> list[str]:
        """``commands:execute`` and the ``required_permissions`` of the command's processor chain."""
        ...

    def text(self, response: Any) -> str:
        """The plain text of a response, as the MCP command tools return it."""
        ...


def missing_permissions(required: Sequence[str], granted: Optional[Sequence[str]]) -> list[str]:
    """The permissions of ``required`` that ``granted`` does not cover (the server's matcher: trailing ``*``, renamed permissions)."""
    return [permission for permission in required if not has_qd_permission(granted, permission)]
