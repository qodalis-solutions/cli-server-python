"""Who runs a command: the caller of a CLI request, or the one a plugin runs a command for."""

from __future__ import annotations

import weakref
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


_FLOW_CALLERS: dict[int, "weakref.ref[Any]"] = {}


def mark_flow_caller(caller: Any) -> Any:
    """Marks one object as the identity of a step of a flow run and returns it: only the flows engine does this.  The mark belongs to that object, so
    a copy (``dataclasses.replace``, ``copy.copy``, ``copy.deepcopy``, pickle, a new object built from its fields) is an ordinary account.  Everything that
    reads ``flow`` of a caller or of an auth context honours it only when :func:`is_flow_caller` says so (spec 19.2)."""
    key = id(caller)
    _FLOW_CALLERS[key] = weakref.ref(caller, lambda _ref, key=key: _FLOW_CALLERS.pop(key, None))
    return caller


def is_flow_caller(obj: Any) -> bool:
    """True for the very object the flows engine marked (never for a copy of it, nor for an object that only carries a ``flow`` attribute)."""
    ref = _FLOW_CALLERS.get(id(obj))
    return ref is not None and ref() is obj
