"""Server events: the event bus contract shared by the server and its plugins.

An event has a ``type`` (``namespace:name``, e.g. ``job:completed``), a UTC timestamp, the publisher's fields (``data``, camelCase keys)
and an audience.  The bus decides who may receive it from the type's *declaration* (contract 3A.1); the publisher's audience can only
narrow it.  On the legacy socket (``/ws/v1/qcli/events``) an event is one flat JSON object ``{"type", "timestamp", **data}``.
"""

from __future__ import annotations

import json
import math
import re
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable, Optional, Protocol, Union, runtime_checkable

#: Keys of the wire object that the publisher's fields cannot replace.
RESERVED_EVENT_FIELDS = ("type", "timestamp")


@dataclass(frozen=True)
class CliEventAudience:
    """Who receives an event over the events WebSocket (never sent on the wire to a client).

    As a publisher's argument: ``permission`` / ``user_id`` / ``user_ids`` name who the event is meant for; the declaration of the type
    is the outer limit and this can only narrow it.  The bus fills the other fields from the declaration: ``authenticated`` (every
    signed-in user), ``internal`` (nobody outside the server's own code) and ``narrow`` (what the publisher narrowed to).
    In-process subscribers receive every event regardless."""

    permission: Optional[str] = None
    user_id: Optional[str] = None
    #: Several users (a publisher's narrowing).
    user_ids: Optional[tuple] = None
    authenticated: bool = False
    internal: bool = False
    #: ``{"userId"?, "userIds"?, "permission"?}``: the person must also be this user or hold this permission (either, when both).
    narrow: Optional[dict] = None

    @property
    def is_everyone(self) -> bool:
        return not (self.permission or self.user_id is not None or self.user_ids is not None or self.authenticated or self.internal)

    @staticmethod
    def everyone() -> "CliEventAudience":
        return CliEventAudience()

    @staticmethod
    def with_permission(permission: str) -> "CliEventAudience":
        return CliEventAudience(permission=permission)

    @staticmethod
    def user(user_id: str) -> "CliEventAudience":
        return CliEventAudience(user_id=user_id)

    def to_dict(self) -> dict[str, Any]:
        """The camelCase object the broker transports carry (``qcliaudience``) and the shared vectors use."""
        out: dict[str, Any] = {}
        if self.permission:
            out["permission"] = self.permission
        if self.user_id is not None:
            out["userId"] = self.user_id
        if self.user_ids is not None:
            out["userIds"] = list(self.user_ids)
        if self.authenticated:
            out["authenticated"] = True
        if self.internal:
            out["internal"] = True
        if self.narrow is not None:
            out["narrow"] = {k: (list(v) if k == "userIds" else v) for k, v in self.narrow.items()}
        return out

    @staticmethod
    def from_dict(value: Optional[dict]) -> "CliEventAudience":
        v = value or {}
        narrow = v.get("narrow")
        return CliEventAudience(
            permission=v.get("permission") or None, user_id=v.get("userId"),
            user_ids=tuple(v["userIds"]) if isinstance(v.get("userIds"), list) else None,
            authenticated=v.get("authenticated") is True, internal=v.get("internal") is True,
            narrow=dict(narrow) if isinstance(narrow, dict) else None,
        )


#: Who may receive a declared type outside the server's own code (contract 3A.1): ``"internal"``, ``"authenticated"`` or
#: ``{"permission"?: str, "user"?: bool}``.
CliEventAudienceSpec = Union[str, dict]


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
    #: Never leaves this process.
    local: bool = False
    #: Set on a delayed event when it is released: the time the publish was asked for (``timestamp`` is then the release time).  Contract 28.1.
    requested_at: Optional[str] = None

    def to_message(self) -> dict[str, Any]:
        """The flat wire object: ``type``, ``timestamp`` and the data fields (never the envelope: a data field such as
        ``id`` would collide)."""
        message = {k: v for k, v in self.data.items() if k not in RESERVED_EVENT_FIELDS}
        return {"type": self.type, "timestamp": self.timestamp, **message}

    def to_dict(self) -> dict[str, Any]:
        """The camelCase document of the shared vectors (``id``, ``type``, ``timestamp``, ``data``, ``audience``, ``source``, ``correlationId``?,
        ``causationId``?, ``hops``)."""
        out: dict[str, Any] = {
            "id": self.id, "type": self.type, "timestamp": self.timestamp, "data": self.data,
            "audience": self.audience.to_dict(), "source": self.source,
        }
        if self.correlation_id:
            out["correlationId"] = self.correlation_id
        if self.causation_id:
            out["causationId"] = self.causation_id
        out["hops"] = self.hops
        if self.local:
            out["local"] = True
        if self.requested_at:
            out["requestedAt"] = self.requested_at
        return out

    @staticmethod
    def from_dict(value: dict[str, Any]) -> "CliEvent":
        return CliEvent(
            type=value["type"], timestamp=value["timestamp"], data=dict(value.get("data") or {}),
            audience=CliEventAudience.from_dict(value.get("audience")), id=value["id"], source=value.get("source") or "core",
            correlation_id=value.get("correlationId") or None, causation_id=value.get("causationId") or None,
            hops=whole_hops(value.get("hops")), local=value.get("local") is True,
            requested_at=value.get("requestedAt") if isinstance(value.get("requestedAt"), str) and value.get("requestedAt") else None,
        )


@dataclass(frozen=True)
class CliEventPublishOptions:
    """What a publisher may set on the envelope of an event; everything is optional."""

    id: Optional[str] = None
    source: Optional[str] = None
    correlation_id: Optional[str] = None
    causation_id: Optional[str] = None
    hops: Optional[int] = None
    #: The event never leaves this process: it reaches this copy's broadcast subscribers only.
    local: bool = False
    #: The time of the event is the server's: a ``timestamp`` inside ``data`` is not honoured.  Set for what a person or a flow hands over
    #: (``events publish``, the HTTP route, a ``publish_event`` step); server code that publishes its own time leaves it out (contract 21.3).
    server_time: bool = False
    #: Deliver the event at this time, an ISO 8601 time with a zone at most 7 days ahead (earlier than now: at once).  The event waits in the scheduled
    #: events store and is published as an ordinary event when due (contract 28.1).  Not with ``local``.
    not_before: Optional[str] = None
    #: Set by the bus when it releases a scheduled event: the time it was asked for.
    requested_at: Optional[str] = None
    #: A delayed event's owner: the user name of the signed-in person or token that asked.  At most 500 scheduled events per owner (contract 30); code that
    #: schedules leaves it out.
    requested_by: Optional[str] = None


#: Limits the bus checks before a transport sees an event (contract 21.3).
CLI_EVENT_LIMITS = {"type": 200, "id": 64, "source": 100, "dataBytes": 256 * 1024}


_CONTROL_CHARACTERS = re.compile("[\u0000-\u001f\u007f-\u009f]")


def cli_event_limit_problem(type: str, data: Optional[dict], options: Any = None) -> Optional[str]:  # noqa: A002
    """Why an event is beyond the limits (``None`` when it is within them).  The bus refuses such an event; the route and the command
    answer 400 ``invalid_event``.  ``options`` may be anything with ``id`` and ``source`` attributes."""
    if len(type) > CLI_EVENT_LIMITS["type"]:
        return f"the event type is longer than {CLI_EVENT_LIMITS['type']} characters"
    # A type is printed in terminals and tables: no control characters (contract 30)
    if _CONTROL_CHARACTERS.search(type):
        return "the event type contains control characters"
    event_id = getattr(options, "id", None)
    if event_id is not None and len(event_id) > CLI_EVENT_LIMITS["id"]:
        return f"the event id is longer than {CLI_EVENT_LIMITS['id']} characters"
    source = getattr(options, "source", None)
    if source is not None and len(source) > CLI_EVENT_LIMITS["source"]:
        return f"the event source is longer than {CLI_EVENT_LIMITS['source']} characters"
    try:
        size = len(json.dumps(data or {}, ensure_ascii=False, separators=(",", ":"), default=_json_default).encode("utf-8"))
    except (TypeError, ValueError):
        return "the event data cannot be written as JSON"
    if size > CLI_EVENT_LIMITS["dataBytes"]:
        return f"the event data is larger than {CLI_EVENT_LIMITS['dataBytes'] // 1024} KB"
    return None


def _json_default(value: Any) -> Any:
    if isinstance(value, datetime):
        return value.isoformat()
    raise TypeError(f"not JSON serializable: {type(value).__name__}")


@dataclass(frozen=True)
class CliEventDeclaration:
    """An event type a plugin (or the core) publishes, listed by the event catalog
    (``GET /api/v1/qcli/events/catalog``, the ``events catalog`` command)."""

    #: ``namespace:name``, e.g. ``job:completed``.
    type: str
    description: str
    #: Heading the catalog groups it under, usually the plugin's name.
    group: str
    #: Deprecated: write ``audience={"permission": ...}``.  Accepted from plugins outside this repository.
    permission: Optional[str] = None
    #: JSON Schema of ``data``: only the top-level properties it names leave the server.
    schema: Optional[dict[str, Any]] = None
    #: An example ``data``.
    sample: Optional[dict[str, Any]] = None
    #: Whether ``events publish`` and the ``publish_event`` step may publish this type (default False): a declared type belongs to the plugin that
    #: declares it, so a person cannot forge it.  A type the catalog does not know can be published.
    publishable: bool = False
    #: Who may receive it outside the server's own code (required; an undeclared type is ``internal``).
    audience: Optional[CliEventAudienceSpec] = None
    #: Whether the bus keeps the type in its history ring (default True; False for high-volume plumbing such as ``cache:invalidated``).
    history: bool = True
    #: Published local whatever the caller passes: it never leaves the process.
    local: Optional[bool] = None
    #: Whether the type may start or resume automation (default True; False for local types).
    triggers: Optional[bool] = None


def whole_hops(value: Any) -> int:
    """``hops`` as the envelope keeps it: a whole number above 0, else 0."""
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else 0


CliEventHandler = Callable[[CliEvent], Union[Awaitable[None], None]]
CliEventBatchHandler = Callable[[list], Union[Awaitable[None], None]]
#: A function sending one raw message to the events sockets (the pre-bus plugin parameter).
CliEventBroadcastFn = Callable[[dict], Any]


@runtime_checkable
class ICliEventBus(Protocol):
    """The server's event bus (``CliServerResult.event_bus``).

    ``publish`` never fails the action that publishes: a handler's exception is logged and the other handlers still run.
    Broadcast handlers run in subscription order; ``publish`` returns when they all completed."""

    async def publish(
        self,
        type: str,  # noqa: A002 - the spec's name
        data: dict[str, Any] | None = None,
        audience: CliEventAudience | None = None,
        *,
        options: CliEventPublishOptions | None = None,
    ) -> None: ...

    def subscribe(self, pattern: str, handler: CliEventHandler, options: Any = None) -> Callable[[], None]:
        """Call ``handler`` for every event whose type matches ``pattern`` (``*``, ``ns:*`` or an exact type); with
        ``options.group`` one copy of the group acts on each event.  Returns the unsubscribe function."""
        ...


def cli_event_pattern_matches(type: str, pattern: str) -> bool:  # noqa: A002
    """``*`` matches every type, ``ns:*`` every type starting with ``ns:``; any other pattern must equal the type."""
    if pattern == "*":
        return True
    if pattern.endswith(":*"):
        return type.startswith(pattern[:-1])
    return type == pattern


def to_cli_event_message(event: Any) -> dict[str, Any]:
    """The flat wire message of an event: ``{**data, type, timestamp}`` (``type`` and ``timestamp`` win)."""
    return {**event.data, "type": event.type, "timestamp": event.timestamp}


def is_cli_event_bus(value: Any) -> bool:
    """True for an event bus (duck-typed: plugins may hold another copy of this package)."""
    return value is not None and callable(getattr(value, "publish", None)) and callable(getattr(value, "subscribe", None))


_ISO_8601 = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d{1,9})?(Z|[+-]\d{2}:\d{2})$")


def utc_timestamp(value: datetime | None = None) -> str:
    """ISO 8601 UTC with milliseconds, e.g. ``2026-11-06T10:15:00.000Z``."""
    value = value or datetime.now(timezone.utc)
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _to_iso_timestamp(value: Any) -> str:
    # Only an ISO 8601 time is a time (a longer or free-form text is not kept: it would reach every socket as the event's `time`)
    if isinstance(value, str) and len(value) <= 30 and _ISO_8601.match(value):
        try:
            datetime.fromisoformat(value[:-1] + "+00:00" if value.endswith("Z") else value)
            return value
        except ValueError:
            pass
    if isinstance(value, bool):
        return utc_timestamp()
    if isinstance(value, (int, float)) and math.isfinite(value):
        try:
            return utc_timestamp(datetime.fromtimestamp(value / 1000, timezone.utc))
        except (OverflowError, OSError, ValueError):
            return utc_timestamp()
    if isinstance(value, datetime):
        return utc_timestamp(value)
    return utc_timestamp()


def create_cli_event(
    type: str,  # noqa: A002
    data: dict[str, Any] | None = None,
    audience: CliEventAudience | None = None,
    options: CliEventPublishOptions | None = None,
) -> CliEvent:
    """Builds the event a bus delivers: ``timestamp`` from the data when the publisher set one (an ISO string, epoch milliseconds or a
    ``datetime``), otherwise now (always now with ``options.server_time``)."""
    fields = dict(data or {})
    fields.pop("type", None)
    stamp = fields.pop("timestamp", None)
    o = options or CliEventPublishOptions()
    return CliEvent(
        type=type, timestamp=utc_timestamp() if o.server_time else _to_iso_timestamp(stamp), data=fields,
        audience=audience or CliEventAudience(), id=o.id or str(uuid.uuid4()), source=o.source or "core",
        correlation_id=o.correlation_id or None, causation_id=o.causation_id or None, hops=whole_hops(o.hops), local=bool(o.local),
        requested_at=o.requested_at or None,
    )


class _BroadcastEventBus:
    """A bus over a raw broadcast function (plugins written before the bus): each event goes to the function as its flat wire message,
    then to the bus's own subscribers.  A group is a broadcast subscription here (one process)."""

    def __init__(self, broadcast: CliEventBroadcastFn) -> None:
        self._broadcast = broadcast
        self._handlers: list = []

    async def publish(self, type: str, data=None, audience=None, *, options=None) -> None:  # noqa: A002
        import inspect
        import logging

        log = logging.getLogger(__name__)
        event = create_cli_event(type, data, audience, options)
        try:
            result = self._broadcast(event.to_message())
            if inspect.isawaitable(result):
                await result
        except Exception:
            log.exception("[events] broadcasting %s failed", type)
        for entry in list(self._handlers):
            if not cli_event_pattern_matches(type, entry[0]):
                continue
            try:
                result = entry[1](event)
                if inspect.isawaitable(result):
                    await result
            except Exception:
                log.exception("[events] handler of %s failed for %s", entry[0], type)

    def subscribe(self, pattern: str, handler: CliEventHandler, options: Any = None) -> Callable[[], None]:
        entry = (pattern, handler)
        self._handlers.append(entry)

        def unsubscribe() -> None:
            for i, e in enumerate(self._handlers):
                if e is entry:
                    del self._handlers[i]
                    return

        return unsubscribe


def cli_event_bus_from_broadcast(broadcast: CliEventBroadcastFn) -> ICliEventBus:
    """A bus for plugins built with a raw broadcast function instead of the server's bus.  The server's ``broadcast_message`` publishes on
    the server bus, so the catalog decides who receives it (an undeclared type reaches nobody)."""
    return _BroadcastEventBus(broadcast)  # type: ignore[return-value]


class _SourceStampedEventBus:
    """A view of a bus that stamps a source on every event it publishes; ``options.source`` is ignored: a plugin cannot name another source."""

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
            id=o.id, source=self._source, correlation_id=o.correlation_id, causation_id=o.causation_id, hops=o.hops,
            local=o.local, server_time=o.server_time, not_before=o.not_before, requested_at=o.requested_at, requested_by=o.requested_by,
        )
        await self._bus.publish(type, data, audience, options=stamped)

    async def publish_checked(
        self,
        type: str,  # noqa: A002
        data: dict[str, Any] | None = None,
        audience: CliEventAudience | None = None,
        *,
        options: CliEventPublishOptions | None = None,
    ) -> None:
        o = options or CliEventPublishOptions()
        stamped = CliEventPublishOptions(
            id=o.id, source=self._source, correlation_id=o.correlation_id, causation_id=o.causation_id, hops=o.hops,
            local=o.local, server_time=o.server_time, not_before=o.not_before, requested_at=o.requested_at, requested_by=o.requested_by,
        )
        checked = getattr(self._bus, "publish_checked", None)
        if checked is None:
            await self._bus.publish(type, data, audience, options=stamped)
            return
        await checked(type, data, audience, options=stamped)

    def subscribe(self, pattern: str, handler: CliEventHandler, options: Any = None) -> Callable[[], None]:
        from dataclasses import replace

        from .transport import CliEventSubscribeOptions

        # Every subscription carries its plugin's source (a group's, and a plain handler's for ``GET /events/subscribers``)
        options = replace(options, source=self._source) if options is not None else CliEventSubscribeOptions(source=self._source)
        return self._bus.subscribe(pattern, handler, options)

    def subscribe_batch(self, pattern: str, handler: CliEventBatchHandler, options: Any) -> Callable[[], None]:
        from dataclasses import replace

        return self._bus.subscribe_batch(pattern, handler, replace(options, source=self._source))  # type: ignore[attr-defined]

    def __getattr__(self, name: str) -> Any:
        # read-only helpers of the real bus (``idle`` and so on) are reachable; publishing paths are not
        if name in ("idle",):
            return getattr(self._bus, name)
        raise AttributeError(name)


def cli_event_bus_with_source(bus: ICliEventBus, source: str) -> ICliEventBus:
    """A view of ``bus`` that stamps ``source`` on every event it publishes (an ``options.source`` is ignored: a plugin cannot name another
    source; only the host's own bus reference may); ``subscribe`` passes through.  The server hands each plugin such a view.  A bus that is
    already such a view for ``source`` is returned as it is."""
    if isinstance(bus, _SourceStampedEventBus) and bus._source == source:
        return bus
    return _SourceStampedEventBus(bus, source)  # type: ignore[return-value]


def resolve_cli_event_bus(target: Any) -> Optional[ICliEventBus]:
    """The bus behind a plugin's events parameter: the bus itself, a bus over a broadcast function, or none."""
    if target is None:
        return None
    if is_cli_event_bus(target):
        return target
    if callable(target):
        return cli_event_bus_from_broadcast(target)
    return None


class CliEventPermissions:
    """Permissions the server's events need (audiences of the event catalog)."""

    JOBS_READ = "jobs:read"
    USERS_READ = "users:read"
    GROUPS_READ = "groups:read"
    TOKENS_READ = "tokens:read"
    SESSIONS_READ = "sessions:read"
    FILES_READ = "files:read"
    AUDIT_READ = "audit:read"
    LOGS_READ = "logs:read"
