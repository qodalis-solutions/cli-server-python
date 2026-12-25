"""The event transport contract (contract 4.4): moves events between copies of a server and to the groups."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Optional, Protocol, runtime_checkable

from .cli_event import CliEvent, CliEventAudience, CliEventBatchHandler, CliEventHandler, CliEventPublishOptions


@dataclass(frozen=True)
class CliEventSubscribeOptions:
    """Options of ``subscribe``: without ``group`` a handler is a broadcast subscriber of this copy; with one, one copy of the group acts on each event."""

    #: ``<plugin>.<purpose>`` (``flows.triggers``): delivery is at least once to one handler of the group; handlers must be idempotent (``event.id`` is stable).
    group: Optional[str] = None
    #: Failed deliveries before the event is a dead letter of the group (default 5, 1 to 10).
    max_attempts: Optional[int] = None
    #: Batch group: the most events one call of the handler gets (1 to 200, default 50).
    max_batch: Optional[int] = None
    #: Deliveries of this group one copy runs at the same time on a durable transport (default 10, 1 to 100).
    parallel: Optional[int] = None
    #: Stamped by the plugin's view of the bus (the id of the plugin that subscribes); a plugin cannot set it.
    source: Optional[str] = None
    #: What this subscription does, in a sentence (``GET /events/subscribers``).
    title: Optional[str] = None
    #: Plumbing of the server rather than a reaction a person set up.  Honoured for the core and the official plugins only; any other plugin's
    #: claim is dropped (the title stays).
    system: Optional[bool] = None


#: A group name: ``<plugin>.<purpose>``.
EVENT_GROUP_NAME = re.compile(r"^[a-z][a-z0-9-]*(\.[a-z][a-z0-9-]*)+$")
#: The fixed delays (milliseconds) before the 2nd, 3rd, ... delivery of one event to one group; the last repeats.
EVENT_RETRY_DELAYS_MS = (5_000, 30_000, 180_000, 1_080_000)
DEFAULT_EVENT_ATTEMPTS = 5
DEFAULT_EVENT_PARALLEL = 10
MAX_EVENT_PARALLEL = 100
DEFAULT_EVENT_BATCH = 50
MAX_EVENT_BATCH = 200
#: A handler that runs longer than this is a failed delivery.
EVENT_HANDLER_TIMEOUT_MS = 60_000
#: The plugin service the outbox relay publishes through.
EVENTS_RELAY_SERVICE = "events.relay"


def event_retry_delay(attempt: int) -> int:
    """The delay (milliseconds) before delivery number ``attempt + 1`` of an event whose ``attempt``-th delivery (1-based) just failed."""
    return EVENT_RETRY_DELAYS_MS[min(max(attempt, 1), len(EVENT_RETRY_DELAYS_MS)) - 1]


@dataclass
class CliEventGroup:
    name: str
    pattern: str
    max_attempts: int
    handler: CliEventHandler
    #: The plugin that subscribed.
    source: str = "core"
    #: Deliveries one copy runs at the same time (default 10).
    parallel: Optional[int] = None
    #: A batch group: ``(max_batch, handler)``: the handler gets a list and succeeds or fails as a whole; ``handler`` then wraps it for one event.
    batch: Optional[tuple] = None


@dataclass
class CliEventGroupStats:
    group: str
    pattern: str
    source: str
    pending: int = 0
    in_flight: int = 0
    dead: int = 0
    last_delivered_at: Optional[str] = None

    def to_dict(self) -> dict[str, Any]:
        out = {"group": self.group, "pattern": self.pattern, "source": self.source, "pending": self.pending, "inFlight": self.in_flight, "dead": self.dead}
        if self.last_delivered_at:
            out["lastDeliveredAt"] = self.last_delivered_at
        return out


@dataclass
class CliEventTransportStats:
    name: str
    durable: bool
    groups: list = field(default_factory=list)
    instances: Optional[int] = None

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"name": self.name, "durable": self.durable, "groups": [g.to_dict() for g in self.groups]}
        if self.instances is not None:
            out["instances"] = self.instances
        return out


@dataclass
class CliEventDeadLetter:
    id: str
    group: str
    event: CliEvent
    attempts: int
    #: The last failure's message, at most 2,000 characters.
    error: str
    failed_at: str

    def to_dict(self) -> dict[str, Any]:
        return {"id": self.id, "group": self.group, "event": self.event.to_dict(), "attempts": self.attempts, "error": self.error, "failedAt": self.failed_at}


@dataclass
class CliEventTransportHost:
    instance_id: str
    #: Delivers an event another copy published to this copy's broadcast subscribers.
    deliver_broadcast: Callable[[CliEvent], Awaitable[None]]
    log_warn: Callable[..., None]
    log_error: Callable[..., None]
    health_ok: Callable[[], None]
    health_failing: Callable[[str], None]
    #: Tells the bus what happened to a delivery to one of this copy's groups, for the event stats (contract 27.1): ``observe(group, outcome, event,
    #: error=None)`` with ``outcome`` ``delivered``, ``failed`` (the handler raised or timed out; ``error`` is its message), ``retried`` (a failed one
    #: will be delivered again) or ``dead`` (it became a dead letter).  A transport calls it once per outcome, never waits for it and never fails
    #: because of it.  ``None`` when the server keeps no stats.
    observe: Optional[Callable[..., None]] = None


@runtime_checkable
class ICliEventTransport(Protocol):
    """Moves events between copies of a server and to the groups (contract 4.4)."""

    name: str
    #: Groups and dead letters survive a restart.
    durable: bool

    async def start(self, host: CliEventTransportHost) -> None: ...
    async def stop(self) -> None: ...
    async def publish(self, events: list) -> None:
        """Accepts events for every group and every other copy.  Raises when it could not."""
    async def add_group(self, group: CliEventGroup) -> None: ...
    async def remove_group(self, name: str) -> None: ...
    async def stats(self) -> CliEventTransportStats: ...
    async def dead_letters(self, group: str, page: int, size: int) -> tuple: ...
    async def replay(self, group: str, ids: Optional[list] = None) -> int: ...
    async def discard(self, group: str, ids: Optional[list] = None) -> int: ...
    # Optional: ``async def delivered_to(self, group, page, size) -> tuple`` (``(events, total)``, newest first) for ``GET /events/history?subscriber=``;
    # only a transport that records its deliveries has it, the others leave it out and the route answers ``recorded: false``.


@runtime_checkable
class CliEventRelay(Protocol):
    """Publishes for a caller that must see a refusal: the transport takes the event first and this copy's broadcast subscribers get it after;
    when the transport refuses, nothing is delivered and this raises (the caller keeps the event)."""

    async def publish(self, type: str, data: Optional[dict] = None, audience: Optional[CliEventAudience] = None, options: Optional[CliEventPublishOptions] = None) -> None: ...  # noqa: A002
