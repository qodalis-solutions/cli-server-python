"""The server's event bus (``CliServerResult.event_bus``).

Broadcast handlers run in subscription order; a handler that raises is logged and the others still run, so publishing never fails the action that
publishes.  The bus decides, once, who may see an event (contract 3A.1): the declaration's audience (an undeclared type is internal), the owner of a
declared type (a publish from another source is refused unless the type is ``publishable``), and the chain: an event published while a handler runs
takes that event as its cause (``causation_id``, ``correlation_id``, ``hops + 1``), and a chain over 16 hops is dropped.  Events travel over a
transport (memory by default): groups act once across copies, at least once, with retries and dead letters."""

from __future__ import annotations

import asyncio
import contextvars
import inspect
import logging
import time
import uuid
from dataclasses import dataclass, replace
from typing import Any, Callable, Optional

from qodalis_cli_server_abstractions.events import (
    DEFAULT_EVENT_ATTEMPTS,
    DEFAULT_EVENT_BATCH,
    DEFAULT_EVENT_PARALLEL,
    EVENT_GROUP_NAME,
    MAX_EVENT_BATCH,
    MAX_EVENT_HOPS,
    MAX_EVENT_PARALLEL,
    CliEvent,
    CliEventAudience,
    CliEventDeadLetter,
    CliEventGroup,
    CliEventHandler,
    CliEventPublishOptions,
    CliEventSubscribeOptions,
    CliEventTransportHost,
    CliEventTransportStats,
    cli_event_limit_problem,
    cli_event_pattern_matches,
    create_cli_event,
    event_subscriber_key,
    is_official_source,
    resolve_event_audience,
    utc_timestamp,
)

from ..events.memory_transport import MemoryEventTransport
from ..events.stats import CliEventStats

logger = logging.getLogger(__name__)

__all__ = ["CliEventBus", "CliEventRefusedError", "EVENT_HISTORY_SIZE", "MAX_HELD_EVENTS", "utc_timestamp"]

#: Events published before the bus attached to its transport are held, up to this many.
MAX_HELD_EVENTS = 10_000
#: The events this copy saw last (published here or delivered from another copy).
EVENT_HISTORY_SIZE = 1_000

#: The event being handled in this async context: what an event published from a handler takes as its cause.
_chain: "contextvars.ContextVar[Optional[CliEvent]]" = contextvars.ContextVar("qcli_event_chain", default=None)


def current_event() -> Optional[CliEvent]:
    """The event whose handler is running in this async context, if any."""
    return _chain.get()


class CliEventRefusedError(Exception):
    """The bus refuses this event for good (it belongs to another plugin, is over a limit or too deep): retrying will never help."""

    refused = True

    def __init__(self, reason: str) -> None:
        super().__init__(f"refused: {reason}")


def _wrap_chain(event: CliEvent, call: Callable[[], Any]) -> Any:
    """Runs ``call`` with ``event`` as the current event; an awaitable result keeps it while it runs (inside the task that awaits it)."""
    token = _chain.set(event)
    try:
        result = call()
    finally:
        _chain.reset(token)
    if inspect.isawaitable(result):
        async def run() -> None:
            # Set while the handler runs and put back after: the task that awaits this is often the publisher's own
            token = _chain.set(event)
            try:
                await result
            finally:
                _chain.reset(token)

        return run()
    return None


@dataclass
class _Subscription:
    pattern: str
    handler: Any
    source: str = "core"
    title: Optional[str] = None
    system: bool = False
    #: Works like any subscription but is not listed (the socket fan-out, ``events tail``).
    unlisted: bool = False
    #: The key and the description the event numbers count this subscription under (contract 27.1).
    stat_key: str = ""
    stat_meta: Optional[dict] = None


class CliEventBus:
    """Publishes events to subscribers (implements ``ICliEventBus``)."""

    def __init__(
        self,
        catalog: Optional[Callable[[], Any]] = None,
        instance_id: Optional[str] = None,
        transport: Any = None,
        health: Any = None,
        stats: bool = True,
        stats_clock: Optional[Callable[[], float]] = None,
    ) -> None:
        #: ``catalog()`` answers the event catalog (``find(type)``); without one every type is undeclared, so internal.
        self._catalog = catalog
        self.instance_id = instance_id or str(uuid.uuid4())
        self._health = health
        #: The event numbers of this copy (contract 27.1); ``None`` when switched off (``stats=False``).
        self.stats: Optional[CliEventStats] = CliEventStats(stats_clock) if stats else None
        self._handlers: list = []
        self._logged_at: dict[str, float] = {}
        self._transport_is_failing = False
        # Set while a handler error is logged: a captured log line is an event too (``log:entry``), so failures while logging, or while
        # handling ``log:*`` events, are not logged again.
        self._reporting = False
        self._trusted: dict[str, set] = {}
        self._held: list = []
        self._groups: dict[str, CliEventGroup] = {}
        #: Title and system flag of each group, for ``GET /events/subscribers``.
        self._group_meta: dict[str, tuple] = {}
        self._history: list = []
        self._stopped = False
        self._starting: Optional["asyncio.Future"] = None
        self._tasks: set = set()
        # The default transport is usable at once; a transport plugin replaces it before the server starts the bus
        self._transport = transport or MemoryEventTransport()
        self._transport_started = False
        if transport is None:
            # Memory needs no waiting: it is attached now, so a publish right after construction is not held
            self._transport_started = True
            self._start_memory_now()

    # ------------------------------------------------------------------ transport

    def _host(self) -> CliEventTransportHost:
        health = self._health

        def warn(message: str, error: Any = None) -> None:
            logger.warning("%s%s", message, f": {error}" if error else "")

        def err(message: str, error: Any = None) -> None:
            logger.error("%s%s", message, f": {error}" if error else "")

        return CliEventTransportHost(
            instance_id=self.instance_id, deliver_broadcast=self._deliver_from_other_copy, log_warn=warn, log_error=err,
            health_ok=self._transport_ok, health_failing=self._transport_failing,
            observe=self._observe if self.stats is not None else None,
        )

    def _observe(self, group: str, outcome: str, event: CliEvent, error: Optional[str] = None) -> None:
        """What a transport tells about a delivery to one of this copy's groups (contract 27.1)."""
        stats = self.stats
        if stats is None:
            return
        g = self._groups.get(group)
        source = g.source if g else "core"
        key = event_subscriber_key({"kind": "handler", "pattern": g.pattern if g else "", "source": source, "group": group})
        counter = stats.subscriber(key, {"kind": "handler", "source": source, "pattern": g.pattern if g else None, "group": group})  # type: ignore[arg-type]
        if outcome == "delivered":
            stats.delivered_to(counter)
            stats.type_delivered(event.type)
        elif outcome == "failed":
            stats.failed_for(counter, error or "failed")
        elif outcome == "retried":
            stats.retried_for(counter)
        else:
            stats.dead_for(counter)

    def count_subscriber(self, source: str, kind: str, id: str, outcome: str) -> None:  # noqa: A002
        """Counts what one flow or job did with an event (the ``events.subscribers`` service's ``count``): a start and a resume are both an event
        handed to the flow or job."""
        stats = self.stats
        if stats is None:
            return
        key = event_subscriber_key({"kind": kind, "pattern": "", "source": source, "id": id})
        if key is None:
            return
        counter = stats.subscriber(key, {"kind": kind, "source": source, "id": id})
        if outcome == "failed":
            stats.failed_for(counter)
        else:
            stats.delivered_to(counter)

    async def sample_input(self) -> dict:
        """What the sampler records besides the counters: the transport's groups by subscriber key."""
        gauges: dict = {}
        try:
            for g in (await self._transport.stats()).groups:
                gauges[event_subscriber_key({"kind": "handler", "pattern": g.pattern, "source": g.source, "group": g.group})] = {
                    "pending": g.pending, "inFlight": g.in_flight, "dead": g.dead,
                }
        except Exception:  # noqa: BLE001 - the transport does not answer: the gauges are left out of this point
            pass
        return {"now": self.stats.clock() if self.stats else time.time(), "gauges": gauges}

    async def delivered_to(self, group: str, page: int, size: int) -> Optional[tuple]:
        """The events delivered to a group, when the transport records deliveries (``GET /events/history?subscriber=``); ``None`` when it does not."""
        fn = getattr(self._transport, "delivered_to", None)
        return await fn(group, page, size) if fn else None

    def _start_memory_now(self) -> None:
        # The memory transport's start is synchronous in effect (it only keeps the host); run it without a loop
        t = self._transport
        t._host = self._host()  # type: ignore[attr-defined]
        t._stopped = False  # type: ignore[attr-defined]

    @property
    def transport_name(self) -> str:
        return self._transport.name

    def use_transport(self, transport: Any) -> None:
        """Replaces the transport (a transport plugin, while mounting); events and groups wait for :meth:`start`."""
        previous = self._transport
        self._transport = transport
        self._transport_started = False
        self._starting = None
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return  # mounting, before any loop: the memory transport that was there has nothing to stop
        self._spawn(self._stop_quietly(previous))

    @staticmethod
    async def _stop_quietly(transport: Any) -> None:
        try:
            await transport.stop()
        except Exception:  # noqa: BLE001
            pass

    def _spawn(self, coroutine: Any) -> "asyncio.Task":
        task = asyncio.get_running_loop().create_task(coroutine)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    async def start(self) -> None:
        """Attaches to the transport: the groups subscribed so far are added, the held events sent in order.  Called by the server once mounting finished."""
        self._stopped = False
        if self.stats is not None:
            self.stats.start(self.sample_input)
        await self._start_transport()

    async def _start_transport(self) -> None:
        if self._transport_started:
            return
        if self._starting is None:
            self._starting = asyncio.ensure_future(self._do_start())
        try:
            await asyncio.shield(self._starting)
        except BaseException:
            self._starting = None
            raise

    async def _do_start(self) -> None:
        transport = self._transport
        await transport.start(self._host())
        # A group subscribed while the others are being added is added too: look again until none is left, then flip the flag with no await in between
        added: set = set()
        while True:
            pending = [g for name, g in self._groups.items() if name not in added]
            if not pending:
                break
            for group in pending:
                added.add(group.name)
                await transport.add_group(group)
        self._transport_started = True
        held, self._held = self._held, []
        if held:
            await self._send(held)

    async def stop(self) -> None:
        """Stops consuming, waits for running handlers (the transport waits up to 10 s) and stops the transport."""
        self._stopped = True
        if self.stats is not None:
            await self.stats.stop()
        if self._transport_started:
            self._transport_started = False
            self._starting = None
            await self._transport.stop()
        tasks = [t for t in self._tasks if not t.done()]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    async def _deliver_from_other_copy(self, event: CliEvent) -> None:
        # The copy that delivers decides who may receive, from its own catalog; only the publisher's narrowing travelled (contract 21.1), so a type
        # changed or deleted here takes effect here whatever the publishing copy still believed
        catalog = self._catalog() if self._catalog else None
        declared = catalog.find(event.type) if catalog else None
        spec = declared.audience if declared else None
        narrow = event.audience.narrow if event.audience else None
        user_of_spec = event.audience.user_id if (isinstance(spec, dict) and spec.get("user")) else None
        narrow_user = user_of_spec if user_of_spec is not None else (narrow or {}).get("userId")
        n_ids = (narrow or {}).get("userIds")
        event.audience = resolve_event_audience(spec, CliEventAudience(
            user_id=narrow_user, user_ids=tuple(n_ids) if n_ids is not None else None, permission=(narrow or {}).get("permission") or None,
        ))
        self._remember(event)
        await self._run_broadcast(event)

    def _remember(self, event: CliEvent) -> None:
        # Contract 4.6/21.1: no local event and no type that opted out (``log:entry`` would otherwise flood the ring)
        if event.local:
            return
        catalog = self._catalog() if self._catalog else None
        declared = catalog.find(event.type) if catalog else None
        if declared is not None and declared.history is False:
            return
        self._history.append(event)
        if len(self._history) > EVENT_HISTORY_SIZE:
            del self._history[: len(self._history) - EVENT_HISTORY_SIZE]

    def history(self) -> list:
        """The last events this copy saw, oldest first (a copy of the ring)."""
        return list(self._history)

    def _transport_ok(self) -> None:
        self._transport_is_failing = False
        if self._health:
            self._health.ok()

    def _transport_failing(self, message: str) -> None:
        self._transport_is_failing = True
        if self._health:
            self._health.failing(message)

    def _published_ok(self) -> None:
        """A publish the transport accepted is good news about publishing only: while the transport itself says it is failing (a poll, a connection), it is not ``ok``."""
        if self._health and not self._transport_is_failing:
            self._health.ok()

    async def _send(self, events: list) -> None:
        try:
            await self._transport.publish(events)
            self._published_ok()
        except Exception as err:  # noqa: BLE001
            # The event still reached this copy's broadcast subscribers; the rest of the copies miss it
            if self._health:
                self._health.failing(f"events transport {self._transport.name}: {err}")
            self._log_once("transport", f"the {self._transport.name} transport refused {len(events)} event(s): {err}", True)

    async def idle(self) -> None:
        """Resolves when no group delivery of this copy is running (a retry waiting for its delay is not): tests use it instead of sleeping."""
        if self._starting is not None:
            await asyncio.shield(self._starting)
        idle = getattr(self._transport, "idle", None)
        if idle:
            await idle()

    async def transport_stats(self) -> CliEventTransportStats:
        return await self._transport.stats()

    async def dead_letters(self, group: str, page: int, size: int) -> tuple:
        return await self._transport.dead_letters(group, page, size)

    async def replay(self, group: str, ids: Optional[list] = None) -> int:
        return await self._transport.replay(group, ids)

    async def discard(self, group: str, ids: Optional[list] = None) -> int:
        return await self._transport.discard(group, ids)

    async def _run_broadcast(self, event: CliEvent) -> None:
        stats = self.stats
        for sub in list(self._handlers):
            pattern, handler = sub.pattern, sub.handler
            if not cli_event_pattern_matches(event.type, pattern):
                continue
            try:
                result = _wrap_chain(event, lambda h=handler: h(event))
                if result is not None:
                    await result
                if stats is not None and not sub.unlisted:
                    stats.delivered_to(stats.subscriber(sub.stat_key, sub.stat_meta))  # type: ignore[arg-type]
                    stats.type_delivered(event.type)
            except Exception as err:  # noqa: BLE001 - a failing subscriber never fails the publisher
                if stats is not None and not sub.unlisted:
                    stats.failed_for(stats.subscriber(sub.stat_key, sub.stat_meta), str(err) or err.__class__.__name__)  # type: ignore[arg-type]
                if self._reporting or event.type.startswith("log:"):
                    continue
                self._reporting = True
                try:
                    logger.error("Handler of %s failed for %s: %s", pattern, event.type, err)
                finally:
                    self._reporting = False

    def trust(self, source: str, types: Any) -> None:
        """Lets ``source`` publish these declared types of another source (the server's own admin plugin publishes ``config:changed``)."""
        self._trusted[source] = {*self._trusted.get(source, set()), *types}

    # ------------------------------------------------------------------ publishing

    def _prepare(self, type: str, data: Any, audience: Optional[CliEventAudience], options: Optional[CliEventPublishOptions], strict: bool = False) -> Optional[CliEvent]:  # noqa: A002
        """Builds the event of a publish (chain, source, ownership, audience); ``None`` when it is dropped."""
        parent = _chain.get()
        o = options or CliEventPublishOptions()
        if parent is not None:
            o = replace(
                o,
                causation_id=o.causation_id or parent.id,
                correlation_id=o.correlation_id or parent.correlation_id or parent.id,
                hops=o.hops if o.hops is not None else parent.hops + 1,
            )
        # What a person or a flow hands over carries the server's time (contract 21.3)
        if (options.source if options else None) == "manual":
            o = replace(o, server_time=True)
        event = create_cli_event(type, data, audience, o)
        refused = cli_event_limit_problem(type, event.data, event)
        if refused:
            self._log_once(f"limit:{type[:60]}:{event.source}", f"refused {type[:60]} from {event.source}: {refused}", True)
            if strict:
                raise CliEventRefusedError(refused)
            return None
        if event.hops > MAX_EVENT_HOPS:
            self._log_once(f"hops:{type}", f"dropped {type}: its chain is more than {MAX_EVENT_HOPS} events long")
            if strict:
                raise CliEventRefusedError(f"its chain is more than {MAX_EVENT_HOPS} events long")
            return None
        catalog = self._catalog() if self._catalog else None
        declared = catalog.find(type) if catalog else None
        # The host's own bus reference (source ``core``, which a plugin's view can never claim) may publish any declared type
        if (
            declared is not None and declared.source != event.source and event.source != "core" and not declared.publishable
            and type not in self._trusted.get(event.source, ())
        ):
            # Delivered to nobody: the type belongs to its plugin
            self._log_once(f"owner:{type}:{event.source}", f"refused {type} from {event.source}: it belongs to {declared.source}", True)
            if strict:
                raise CliEventRefusedError(f"{type} belongs to {declared.source}, not to {event.source}")
            return None
        # The declaration decides who may see it; the publisher's ``audience`` only narrows it
        event.audience = resolve_event_audience(declared.audience if declared else None, audience)
        if o.local or (declared is not None and declared.local):
            event.local = True
        return event

    async def publish(
        self,
        type: str,  # noqa: A002 - the spec's name
        data: dict[str, Any] | None = None,
        audience: CliEventAudience | None = None,
        *,
        options: CliEventPublishOptions | None = None,
    ) -> None:
        event = self._prepare(type, data, audience, options)
        if event is None:
            return
        if self.stats is not None:
            self.stats.publish(type)
        self._remember(event)
        await self._run_broadcast(event)
        # A local event never leaves this copy: no group, no transport
        if event.local or self._stopped:
            return
        if not self._transport_started:
            self._held.append(event)
            if len(self._held) > MAX_HELD_EVENTS:
                del self._held[: len(self._held) - MAX_HELD_EVENTS]
                self._log_once("held", f"more than {MAX_HELD_EVENTS} events are waiting for the events transport: the oldest were dropped")
            return
        await self._send([event])

    async def publish_durable(
        self, type: str, data: Any = None, audience: Optional[CliEventAudience] = None, options: Optional[CliEventPublishOptions] = None, strict: bool = False,  # noqa: A002
    ) -> None:
        """Publishes for a caller that must see a refusal (the outbox relay): the transport takes the event first, then this copy's broadcast
        subscribers get it; when the transport refuses (or is not started) nothing is delivered and this raises, so the caller keeps the event and
        tries again.  ``strict`` (the host's own reference only): the row is bound by ownership like any publish, and an event the bus refuses for
        good (ownership, limits, hops) raises :class:`CliEventRefusedError` instead of vanishing.  Not on the plugins' view of the bus."""
        event = self._prepare(type, data, audience, options, strict)
        if event is None:
            return
        if self.stats is not None:
            self.stats.publish(type)
        if not event.local:
            if self._stopped or not self._transport_started:
                raise RuntimeError("the events transport is not started")
            try:
                await self._transport.publish([event])
                self._published_ok()
            except Exception as err:
                if self._health:
                    self._health.failing(f"events transport {self._transport.name}: {err}")
                raise
        self._remember(event)
        await self._run_broadcast(event)

    # ------------------------------------------------------------------ subscribing

    def subscribe(self, pattern: str, handler: CliEventHandler, options: Optional[CliEventSubscribeOptions] = None) -> Callable[[], None]:
        if options is not None and options.group is not None:
            return self._subscribe_group(pattern, handler, options)
        source = (options.source if options is not None else None) or "core"
        return self._subscribe_plain(pattern, handler, source, options.title if options is not None else None, bool(options and options.system) and is_official_source(source))

    def subscribe_unlisted(self, pattern: str, handler: CliEventHandler) -> Callable[[], None]:
        """The single fan-out of every event to the sockets, and the tails of ``events tail``: they work like any subscription but are not listed
        as handlers (the ``socket`` entries are the fan-out).  Only the host's own reference has it."""
        return self._subscribe_plain(pattern, handler, "core", None, True, unlisted=True)

    def system_view(self, source: str) -> Any:
        """The bus for a built-in service (the cache): its subscriptions are listed with ``source`` (or the ``source`` they name) and are system
        plumbing.  Only the host has it, never a plugin."""
        bus = self

        class _SystemView:
            async def publish(self, type, data=None, audience=None, *, options=None):  # noqa: A002
                await bus.publish(type, data, audience, options=options)

            def subscribe(self, pattern, handler, options=None):
                named = (options.source if options is not None else None) or source
                if options is not None and options.group is not None:
                    return bus.subscribe(pattern, handler, replace(options, source=named, system=True))
                return bus._subscribe_plain(pattern, handler, named, options.title if options is not None else None, True)

        return _SystemView()

    def subscriptions(self) -> list:
        """What is subscribed through this bus, for ``GET /events/subscribers``: plain handlers and groups, with their source, title, group and whether
        they are system plumbing."""
        out = []
        for h in self._handlers:
            if h.unlisted:
                continue
            row: dict[str, Any] = {"pattern": h.pattern, "source": h.source}
            if h.title:
                row["title"] = h.title
            if h.system:
                row["system"] = True
            out.append(row)
        for g in self._groups.values():
            title, system = self._group_meta.get(g.name, (None, False))
            row = {"pattern": g.pattern, "source": g.source, "group": g.name}
            if title:
                row["title"] = title
            if system:
                row["system"] = True
            out.append(row)
        return out

    def _subscribe_plain(self, pattern: str, handler: CliEventHandler, source: str, title: Optional[str], system: bool, unlisted: bool = False) -> Callable[[], None]:
        entry = _Subscription(
            pattern, handler, source, title or None, system, unlisted,
            stat_key=event_subscriber_key({"kind": "handler", "pattern": pattern, "source": source}) or "",
            stat_meta={"kind": "handler", "source": source, "pattern": pattern},
        )
        self._handlers.append(entry)

        def unsubscribe() -> None:
            # Identity, not equality: the same handler may be subscribed twice.
            for i, sub in enumerate(self._handlers):
                if sub is entry:
                    del self._handlers[i]
                    return

        return unsubscribe

    def subscribe_batch(self, pattern: str, handler: Callable[[list], Any], options: CliEventSubscribeOptions) -> Callable[[], None]:
        """A group whose handler gets a list of events (contract 4.1 "Batches")."""
        if options is None or options.group is None:
            raise ValueError("a batch subscription needs a group")
        max_batch = options.max_batch if options.max_batch is not None else DEFAULT_EVENT_BATCH
        if not isinstance(max_batch, int) or max_batch < 1 or max_batch > MAX_EVENT_BATCH:
            raise ValueError(f"max_batch is 1 to {MAX_EVENT_BATCH}")
        return self._subscribe_group(pattern, lambda e: None, replace(options, max_batch=max_batch), handler)

    def _subscribe_group(self, pattern: str, handler: CliEventHandler, options: CliEventSubscribeOptions, batch: Optional[Callable] = None) -> Callable[[], None]:
        name = options.group
        if not isinstance(name, str) or not EVENT_GROUP_NAME.match(name):
            raise ValueError(f'invalid event group "{name}": use <plugin>.<purpose>, such as flows.triggers')
        if name in self._groups:
            raise ValueError(f"the event group {name} is already subscribed in this process")
        max_attempts = options.max_attempts if options.max_attempts is not None else DEFAULT_EVENT_ATTEMPTS
        if not isinstance(max_attempts, int) or max_attempts < 1 or max_attempts > 10:
            raise ValueError("max_attempts is 1 to 10")
        parallel = options.parallel if options.parallel is not None else DEFAULT_EVENT_PARALLEL
        if not isinstance(parallel, int) or parallel < 1 or parallel > MAX_EVENT_PARALLEL:
            raise ValueError(f"parallel is 1 to {MAX_EVENT_PARALLEL}")
        group = CliEventGroup(
            name=name, pattern=pattern, max_attempts=max_attempts, parallel=parallel, source=options.source or "core",
            # The handler runs inside the event's chain, so what it publishes is caused by it
            handler=lambda event: _wrap_chain(event, lambda: handler(event)),
            # The batch runs inside the chain of its first event
            batch=(options.max_batch, lambda events: _wrap_chain(events[0], lambda: batch(events))) if batch is not None else None,
        )
        self._groups[name] = group
        self._group_meta[name] = (options.title or None, bool(options.system) and is_official_source(group.source))
        if self._transport_started:
            self._apply_group(lambda t: t.add_group_now(group), self._add_group_quietly(group))

        def unsubscribe() -> None:
            if self._groups.get(name) is not group:
                return
            del self._groups[name]
            self._group_meta.pop(name, None)
            if self._transport_started:
                self._apply_group(lambda t: t.remove_group_now(name), self._remove_group_quietly(name))

        return unsubscribe

    def _apply_group(self, now: Callable[[Any], None], later: Any) -> None:
        """Adds or removes a group on the transport.  A transport that can do it synchronously (the memory one) does it at once, so a publish right
        after the subscription reaches the group (and a plugin may subscribe while it mounts, before any event loop runs); another transport is
        told by a task of the running loop."""
        if hasattr(self._transport, "add_group_now"):
            later.close()
            now(self._transport)
            return
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            later.close()
            return
        self._spawn(later)

    async def _add_group_quietly(self, group: CliEventGroup) -> None:
        # A failed add is tried again (a store blip must not leave the group without deliveries); after the last try it is logged as an error
        for attempt, wait in enumerate((0.0, 0.5, 1.0, 2.0)):
            if wait:
                await asyncio.sleep(wait)
            if self._stopped or group.name not in self._groups:
                return
            try:
                await self._transport.add_group(group)
                return
            except Exception as err:  # noqa: BLE001
                if attempt == 3:
                    logger.error("adding the event group %s failed: %s", group.name, err)

    async def _remove_group_quietly(self, name: str) -> None:
        try:
            await self._transport.remove_group(name)
        except Exception:  # noqa: BLE001
            pass

    def _log_once(self, key: str, message: str, error: bool = False) -> None:
        """Logs a refusal once per key per minute (a type published in a loop must not flood the log, which is an event stream too)."""
        now = time.monotonic()
        last = self._logged_at.get(key)
        if last is not None and now - last < 60:
            return
        self._logged_at[key] = now
        if len(self._logged_at) > 1000:  # a key per refused type: forget the ones whose minute has passed
            for old in [k for k, t in self._logged_at.items() if now - t >= 60]:
                del self._logged_at[old]
        if self._reporting:
            return
        self._reporting = True
        try:
            (logger.error if error else logger.warning)("%s", message)
        finally:
            self._reporting = False
