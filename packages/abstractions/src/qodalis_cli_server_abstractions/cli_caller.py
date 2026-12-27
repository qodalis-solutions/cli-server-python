"""Who runs a command: the caller of a CLI request, or the one a plugin runs a command for."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, ClassVar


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


@dataclass(frozen=True)
class FlowCaller(CliCaller):
    """The caller of a step of a flow run: only the flows engine makes one.  Everything that reads ``flow`` of a caller or of an auth context (the plugin
    command executor, ``get_cli_caller()``, the tasks plugin) honours it only when :func:`is_flow_caller` says so, so an auth object a host's adapter
    returns, or a request, can never be taken for a flow (spec 19.2)."""

    _qcli_flow_identity: ClassVar[bool] = True


def is_flow_caller(obj: Any) -> bool:
    """True for a caller (or an auth context built from one) that the flows engine made: judged by the class, never by an attribute of the instance."""
    return getattr(type(obj), "_qcli_flow_identity", False) is True
