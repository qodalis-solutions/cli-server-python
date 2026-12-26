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
    #: ``False`` when dropping the group's pending events loses something that cannot be recomputed: a purge is then refused (409 ``not_purgeable``).
    #: Default true (contract 28.2).
    purge: Optional[bool] = None
    #: What pausing the group does to the rest of the server, in a sentence; the API returns it for the Console to show (contract 28.2).
    pause_effect: Optional[str] = None
    #: A copy starts at most this many deliveries of the group per second (0.1 to 1,000; default none).  Per copy, like ``parallel``: N copies give
    #: N times the rate.  In code only.
    rate_per_second: Optional[float] = None


#: The lowest and highest ``rate_per_second`` of a group.
MIN_EVENT_RATE = 0.1
MAX_EVENT_RATE = 1000

#: A group name: ``<plugin>.<purpose>``.
EVENT_GROUP_NAME = re.compile(r"^(?!(?:paused|instance)\.)(?!.*\.dead\Z)(?!.*\.retry\.)[a-z][a-z0-9-]*(\.[a-z][a-z0-9-]*)+\Z")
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
class CliEventGroupDeclaration:
    """What a subscription says about its group: shown by ``GET /events/groups``."""

    title: Optional[str] = None
    system: Optional[bool] = None
    purge: Optional[bool] = None
    pause_effect: Optional[str] = None

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        if self.title:
            out["title"] = self.title
        if self.system:
            out["system"] = True
        if self.purge is not None:
            out["purge"] = self.purge
        if self.pause_effect:
            out["pauseEffect"] = self.pause_effect
        return out

    @staticmethod
    def from_dict(value: Any) -> Optional["CliEventGroupDeclaration"]:
        if not isinstance(value, dict):
            return None
        return CliEventGroupDeclaration(
            title=value.get("title") if isinstance(value.get("title"), str) and value.get("title") else None,
            system=True if value.get("system") is True else None,
            purge=value.get("purge") if isinstance(value.get("purge"), bool) else None,
            pause_effect=value.get("pauseEffect") if isinstance(value.get("pauseEffect"), str) and value.get("pauseEffect") else None,
        )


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
    #: ``False``: this copy only registers the group (its pattern, limits and declaration) and does not consume it, so every copy can list and operate
    #: it (contract 28.2).  Default true.
    consume: bool = True
    #: Deliveries one copy starts per second (a token bucket of ``max(1, rate_per_second)``); unset: unlimited.
    rate_per_second: Optional[float] = None
    #: The group's declaration (contract 28.2); a transport may keep it, the bus is where it is read.
    declaration: Optional[CliEventGroupDeclaration] = None


@dataclass
class CliEventGroupStats:
    group: str
    pattern: str
    source: str
    pending: int = 0
    in_flight: int = 0
    dead: int = 0
    last_delivered_at: Optional[str] = None
    #: ``paused`` while the group starts no new deliveries (default running).
    state: Optional[str] = None
    max_attempts: Optional[int] = None
    #: The pause survives a restart (the database column; a RabbitMQ pause kept in a shared config store).
    pause_durable: Optional[bool] = None
    #: The group's declaration as a transport stored it with the group (the database transport does; contract 30).
    declaration: Optional[CliEventGroupDeclaration] = None

    def to_dict(self) -> dict[str, Any]:
        out = {"group": self.group, "pattern": self.pattern, "source": self.source, "pending": self.pending, "inFlight": self.in_flight, "dead": self.dead}
        if self.max_attempts is not None:
            out["maxAttempts"] = self.max_attempts
        if self.state:
            out["state"] = self.state
        if self.pause_durable is not None:
            out["pauseDurable"] = self.pause_durable
        if self.declaration is not None:
            out["declaration"] = self.declaration.to_dict()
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
    async def replay(self, group: str, ids: Optional[list] = None, limit: Optional[int] = None, before: Optional[str] = None) -> int:
        """Ids omitted: every dead letter of the group.  ``limit``: at most that many; ``before``: only dead letters that failed before this ISO time
        (what "replay all" uses, so a handler that fails at once cannot keep it going; contract 30).  Answers how many were put back."""
    async def discard(self, group: str, ids: Optional[list] = None, limit: Optional[int] = None, before: Optional[str] = None) -> int: ...
    # Optional: ``async def set_group_state(self, group, state) -> {"durable": bool}`` (``state``: ``running`` or ``paused``; a paused group starts no new
    # deliveries, what runs finishes, claimed but unstarted deliveries are released without counting an attempt), ``async def purge_group(self, group) -> int``
    # (drops the pending deliveries, never the ones in flight or the dead letters) and the attribute ``scheduled_events`` (the store of delayed events this
    # transport brings; contract 28).  A transport without them leaves them out (409 ``not_supported_by_transport``).
    # Optional: ``async def delivered_to(self, group, page, size) -> tuple`` (``(events, total)``, newest first) for ``GET /events/history?subscriber=``;
    # only a transport that records its deliveries has it, the others leave it out and the route answers ``recorded: false``.


@runtime_checkable
class CliEventRelay(Protocol):
    """Publishes for a caller that must see a refusal: the transport takes the event first and this copy's broadcast subscribers get it after;
    when the transport refuses, nothing is delivered and this raises (the caller keeps the event)."""

    async def publish(self, type: str, data: Optional[dict] = None, audience: Optional[CliEventAudience] = None, options: Optional[CliEventPublishOptions] = None) -> None: ...  # noqa: A002
