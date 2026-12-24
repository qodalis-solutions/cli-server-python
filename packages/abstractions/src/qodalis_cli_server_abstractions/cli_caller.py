"""Who runs a command: the caller of a CLI request, or the one a plugin runs a command for."""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True)
class CliCaller:
    """The caller of the CLI request being handled (``get_cli_caller()`` of the server), or the caller a plugin names when it
    runs a command (:class:`~qodalis_cli_server_abstractions.command_access.ICliPluginCommandExecutor`)."""

    user_id: str
    user_name: str
    permissions: list[str] = field(default_factory=list)
    session_id: str | None = None
    #: Set when an API token signed the caller in (e.g. a terminal linked with ``server add``).
    token_id: str | None = None
