"""Who runs a command: the caller of a CLI request, or the one a plugin runs a command for."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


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
    #: Set when a step of a flow run acts (a command or a tool it runs): the plugins that know flows (tasks) treat the call as the flow's: its
    #: membership, its name, one more level of depth.  ``{"id", "name", "runId"?, "hops"?, "correlationId"?}``; ``hops`` is how deep the run is.
    flow: dict[str, Any] | None = None
