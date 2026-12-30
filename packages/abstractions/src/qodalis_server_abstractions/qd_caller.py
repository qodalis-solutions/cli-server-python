"""Who runs a command: the caller of a CLI request, or the one a plugin runs a command for."""

from __future__ import annotations

import contextlib
import inspect
import weakref
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Iterator, TypeVar

T = TypeVar("T")


@dataclass(frozen=True)
class QdToolOrigin:
    """Where a tool call comes from when it is not a person's own request: the assistant passes ``QdToolOrigin("ai", conversation_id)``."""

    kind: str
    id: str | None = None


@dataclass(frozen=True)
class QdCaller:
    """The caller of the CLI request being handled (``get_qd_caller()`` of the server), or the caller a plugin names when it
    runs a command (:class:`~qodalis_server_abstractions.command_access.ICliPluginCommandExecutor`)."""

    user_id: str
    user_name: str
    permissions: list[str] = field(default_factory=list)
    session_id: str | None = None
    #: Set when an API token signed the caller in (e.g. a terminal linked with ``server add``).
    token_id: str | None = None
    #: Set when a step of a flow run acts (a command or a tool it runs): the plugins that know flows (tasks) treat the call as the flow's: its
    #: membership, its name, one more level of depth.  ``{"id", "name", "runId"?, "hops"?, "correlationId"?}``; ``hops`` is how deep the run is.
    flow: dict[str, Any] | None = None
    #: Set while a tool runs on behalf of something other than the person's own request (the assistant): the audit sink copies it into every entry
    #: written during the call as ``metadata["via"]`` and ``metadata["viaId"]``.
    origin: QdToolOrigin | None = None


#: The origin of the running tool call: set by the tool service around a call (a context variable, so it follows the call into its tasks).
_TOOL_ORIGIN: ContextVar[QdToolOrigin | None] = ContextVar("qd_tool_origin", default=None)


def get_qd_tool_origin() -> QdToolOrigin | None:
    """The origin of the running tool call (the caller's, as the tool service sets both), else ``None``."""
    return _TOOL_ORIGIN.get()


@contextlib.contextmanager
def qd_tool_origin(origin: QdToolOrigin | None) -> Iterator[None]:
    """Runs the block with ``origin`` as the origin of the tool call (``None`` clears it)."""
    token = _TOOL_ORIGIN.set(origin)
    try:
        yield
    finally:
        _TOOL_ORIGIN.reset(token)


async def run_with_qd_tool_origin(origin: QdToolOrigin | None, fn: Callable[[], T | Awaitable[T]]) -> T:
    """Calls ``fn`` (a function or a coroutine function) with ``origin`` as the origin of the tool call and awaits its result."""
    with qd_tool_origin(origin):
        result = fn()
        return await result if inspect.isawaitable(result) else result  # type: ignore[return-value]


def with_tool_origin(metadata: dict[str, Any] | None) -> dict[str, Any] | None:
    """``metadata`` with ``via`` / ``viaId`` from the origin of the running tool call, so every audit entry written during the call says where it
    came from.  A ``via`` already in ``metadata`` is kept; without an origin the metadata is returned as it is."""
    origin = get_qd_tool_origin()
    if origin is None or (metadata is not None and metadata.get("via") is not None):
        return metadata
    extra: dict[str, Any] = {"via": origin.kind}
    if origin.id is not None:
        extra["viaId"] = origin.id
    return {**(metadata or {}), **extra}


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
