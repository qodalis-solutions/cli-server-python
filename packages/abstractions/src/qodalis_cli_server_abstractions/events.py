"""Server events: the event bus contract shared by the server and its plugins.

An event has a ``type`` (``namespace:name``, e.g. ``job:completed``), a UTC
timestamp, the publisher's fields (``data``, camelCase keys) and an audience
that decides which event sockets receive it.  On the wire
(``/ws/v1/qcli/events``) it is one flat JSON object:
``{"type": ..., "timestamp": ..., **data}``; the audience is not sent.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Optional, Protocol, Union, runtime_checkable

#: Keys of the wire object that the publisher's fields cannot replace.
RESERVED_EVENT_FIELDS = ("type", "timestamp")


@dataclass(frozen=True)
class CliEventAudience:
    """Who receives an event on the events WebSocket.

    Neither set: every socket.  ``permission``: sockets whose principal has
    it.  ``user_id``: sockets authenticated as that user.  Both: the user
    **or** anyone with the permission.  Sockets without a principal (a server
    without authentication) receive every event; in-process subscribers
    receive every event regardless of the audience."""

    permission: Optional[str] = None
    user_id: Optional[str] = None

    @property
    def is_everyone(self) -> bool:
        return self.permission is None and self.user_id is None

    @staticmethod
    def everyone() -> CliEventAudience:
        return CliEventAudience()

    @staticmethod
    def with_permission(permission: str) -> CliEventAudience:
        return CliEventAudience(permission=permission)

    @staticmethod
    def user(user_id: str) -> CliEventAudience:
        return CliEventAudience(user_id=user_id)


@dataclass
class CliEvent:
    """One published event."""

    type: str
    #: ISO 8601 UTC.
    timestamp: str
    #: The publisher's fields (camelCase), merged into the wire object.
    data: dict[str, Any] = field(default_factory=dict)
    audience: CliEventAudience = field(default_factory=CliEventAudience)
    #: UUID v4, unique per published event.  Not part of the wire message.
    id: str = field(default_factory=lambda: str(uuid.uuid4()))
    #: Who published it: a plugin id, ``core`` by default.  Not part of the wire message.
    source: str = "core"
    #: Links the events of one chain of work (a flow run, a request).
    correlation_id: Optional[str] = None
    #: The ``id`` of the event that caused this one.
    causation_id: Optional[str] = None
    #: How many events in a chain caused this one (0 for a first event); lets a consumer stop loops.
    hops: int = 0

    def to_message(self) -> dict[str, Any]:
        """The flat wire object: ``type``, ``timestamp`` and the data fields (never the envelope: a data field such as
        ``id`` would collide)."""
        message = {k: v for k, v in self.data.items() if k not in RESERVED_EVENT_FIELDS}
        return {"type": self.type, "timestamp": self.timestamp, **message}


@dataclass(frozen=True)
class CliEventPublishOptions:
    """What a publisher may set on the envelope of an event; everything is optional."""

    id: Optional[str] = None
    source: Optional[str] = None
    correlation_id: Optional[str] = None
    causation_id: Optional[str] = None
    hops: Optional[int] = None


@dataclass(frozen=True)
class CliEventDeclaration:
    """An event type a plugin (or the core) publishes, listed by the event catalog
    (``GET /api/v1/qcli/events/catalog``, the ``events catalog`` command)."""

    #: ``namespace:name``, e.g. ``job:completed``.
    type: str
    description: str
    #: Heading the catalog groups it under, usually the plugin's name.
    group: str
    #: Permission of the event's audience; also what ``events publish`` uses as the audience.
    permission: Optional[str] = None
    #: JSON Schema of ``data``.
    schema: Optional[dict[str, Any]] = None
    #: An example ``data``.
    sample: Optional[dict[str, Any]] = None
    #: Whether ``events publish`` and the ``publish_event`` step may publish this type (default False): a declared type belongs to the plugin that declares
    #: it, so a person cannot forge it.  A type the catalog does not know can be published.
    publishable: bool = False


def whole_hops(value: Any) -> int:
    """``hops`` as the envelope keeps it: a whole number above 0, else 0."""
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else 0


CliEventHandler = Callable[[CliEvent], Union[Awaitable[None], None]]


@runtime_checkable
class ICliEventBus(Protocol):
    """The server's event bus (``CliServerResult.event_bus``).

    ``publish`` never fails the action that publishes: a handler's exception
    is logged and the other handlers still run.  Handlers run in subscription
    order; ``publish`` returns when they all completed."""

    async def publish(
        self,
        type: str,  # noqa: A002 - the spec's name
        data: dict[str, Any] | None = None,
        audience: CliEventAudience | None = None,
        *,
        options: CliEventPublishOptions | None = None,
    ) -> None: ...

    def subscribe(self, pattern: str, handler: CliEventHandler) -> Callable[[], None]:
        """Call ``handler`` for every event whose type matches ``pattern``
        (``*``, ``ns:*`` or an exact type); returns the unsubscribe function."""
        ...


def cli_event_pattern_matches(type: str, pattern: str) -> bool:  # noqa: A002
    """``*`` matches every type, ``ns:*`` every type starting with ``ns:``;
    any other pattern must equal the type."""
    if pattern == "*":
        return True
    if pattern.endswith(":*"):
        return type.startswith(pattern[:-1])
    return type == pattern


class _SourceStampedEventBus:
    """A view of a bus that stamps a source on every event published without one."""

    def __init__(self, bus: ICliEventBus, source: str) -> None:
        self._bus = bus
        self._source = source

    async def publish(
        self,
        type: str,  # noqa: A002 - the spec's name
        data: dict[str, Any] | None = None,
        audience: CliEventAudience | None = None,
        *,
        options: CliEventPublishOptions | None = None,
    ) -> None:
        o = options or CliEventPublishOptions()
        stamped = CliEventPublishOptions(
            id=o.id, source=o.source or self._source, correlation_id=o.correlation_id,
            causation_id=o.causation_id, hops=o.hops,
        )
        await self._bus.publish(type, data, audience, options=stamped)

    def subscribe(self, pattern: str, handler: CliEventHandler) -> Callable[[], None]:
        return self._bus.subscribe(pattern, handler)


def cli_event_bus_with_source(bus: ICliEventBus, source: str) -> ICliEventBus:
    """A view of ``bus`` that stamps ``source`` on every event published without one (an explicit ``options.source``
    wins); ``subscribe`` passes through.  The server hands each plugin such a view, so plugins are identified without
    changes.  A bus that is already such a view for ``source`` is returned as it is."""
    if isinstance(bus, _SourceStampedEventBus) and bus._source == source:
        return bus
    return _SourceStampedEventBus(bus, source)


__all__ = [
    "RESERVED_EVENT_FIELDS",
    "CliEvent",
    "CliEventAudience",
    "CliEventDeclaration",
    "CliEventHandler",
    "CliEventPublishOptions",
    "ICliEventBus",
    "cli_event_bus_with_source",
    "cli_event_pattern_matches",
    "whole_hops",
]
