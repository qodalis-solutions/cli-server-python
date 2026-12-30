"""``events``: the catalog, history, publishing, tailing, transport, connections, custom types and dead letters.  Reading needs ``events:read``,
``publish`` needs ``events:publish``, connections, type changes and the list of dead letters need ``events:admin``, replay and discard (``events:operate``) too."""

from __future__ import annotations

import asyncio
import json
import re
import uuid
from typing import Any, Callable, Optional

from qodalis_server_abstractions import (
    CliCommandParameterDescriptor,
    CliCommandProcessor,
    CliOutput,
    CliProcessCommand,
    ICliCommandProcessor,
    ICliStreamCommandProcessor,
    col,
    get_positionals,
)
from qodalis_server_abstractions.qd_caller import QdCaller
from qodalis_server_abstractions.config import has_qd_permission
from qodalis_server_abstractions.events import (
    QdEvent,
    QdEventAudience,
    QdEventPrincipal,
    audience_allows,
    qd_event_limit_problem,
    qd_event_pattern_matches,
    limit_wire_data,
    resolve_event_delay,
    query_event_subscribers,
    validate_event_data,
)

from ..events import QdEventCatalog
from ..events.custom_types import CustomEventTypes, CustomTypeError
from ..security import anonymous_admin_refused
from ..events.stats_api import StatsContext, StatsLookupError, event_stats, event_subscriber_stats, event_type_stats
from ..services.cli_command_executor_service import command_auth, get_qd_caller
from ..services.qd_event_bus import QdEventBus, QdEventGroupError, QdEventScheduleError

READ = "events:read"
PUBLISH = "events:publish"
ADMIN = "events:admin"
OPERATE = "events:operate"
_TYPE_RE = re.compile(r"^[^\s:*]+:[^\s*]+$")
_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f]")

_JSON = CliCommandParameterDescriptor("json", "Print the result as JSON", False, "boolean")
_PAGE = [
    CliCommandParameterDescriptor("page", "Page, from 1", False, "number", None, 1),
    CliCommandParameterDescriptor("size", "Rows per page (1 to 100)", False, "number", None, 20),
]
_GROUP = CliCommandParameterDescriptor("group", "The group, such as flows.triggers", True, "string")


MAX_TAIL_PATTERNS = 20


def _printable(value: Any) -> str:
    """Control characters out of text printed to a terminal (an event is data someone published)."""
    return _CONTROL.sub(" ", str("" if value is None else value))


def _clean_table(out: CliOutput, rows: list, columns: list, **options: Any) -> None:
    """A table whose text cells are cleaned like titles are (contract 30): an event type, a source, a pattern or a key can carry what a person's terminal
    would act on."""
    out.table([[_printable(c) if isinstance(c, str) else c for c in row] for row in rows], columns, **options)


def _int_arg(command: CliProcessCommand, name: str, fallback: int, low: int, high: int) -> int:
    """A whole number from ``low`` to ``high`` in ``--name``, else ``fallback``."""
    raw = (command.args or {}).get(name)
    if isinstance(raw, bool):
        return fallback
    if isinstance(raw, int):
        number: Optional[int] = raw
    elif isinstance(raw, str) and re.fullmatch(r"\d+", raw):
        number = int(raw)
    else:
        number = None
    return number if number is not None and low <= number <= high else fallback


def _unlisted(bus: Any) -> Callable:
    """A tail is a client like a socket: its subscriptions are not listed as handlers (a bus without ``subscribe_unlisted`` lists them)."""
    return getattr(bus, "subscribe_unlisted", None) or bus.subscribe


def _flag(command: CliProcessCommand, name: str) -> bool:
    value = (command.args or {}).get(name)
    return value is True or value == "true"


def _text(command: CliProcessCommand, name: str) -> Optional[str]:
    value = (command.args or {}).get(name)
    return value if isinstance(value, str) and value else None


def _many(command: CliProcessCommand, name: str) -> list:
    raw = (command.args or {}).get(name)
    if raw is None or raw is True:
        return []
    return [str(r) for r in (raw if isinstance(raw, list) else [raw])]


def _holds(permission: str) -> bool:
    """Whether the calling terminal holds a permission (everyone, on a server without sign-in)."""
    caller = get_qd_caller()
    return caller is None or has_qd_permission(caller.permissions, permission)


def _audience_label(a: Any) -> str:
    if isinstance(a, str):
        return a
    if isinstance(a, dict):
        return " or ".join(x for x in [a.get("permission"), "user" if a.get("user") else ""] if x)
    return ""


def _visible_to(event: QdEvent, caller: Any = None, anonymous: bool = False) -> bool:
    """The events the calling terminal may see: its permissions against each event's audience (events:admin sees all)."""
    caller = caller if caller is not None else (None if anonymous else get_qd_caller())
    if caller is None:
        return not event.audience.internal
    if has_qd_permission(caller.permissions, ADMIN):
        return True
    principal = QdEventPrincipal(can=lambda p: has_qd_permission(caller.permissions, p), user_id=caller.user_id)
    return not event.audience.internal and audience_allows(event.audience, principal, True)


def _may_see_fields(audience: Any) -> bool:
    caller = get_qd_caller()
    if caller is None or has_qd_permission(caller.permissions, ADMIN):
        return True
    from ..controllers.events_controller import _resolve_spec

    principal = QdEventPrincipal(can=lambda p: has_qd_permission(caller.permissions, p), user_id=caller.user_id)
    return audience_allows(_resolve_spec(audience), principal, True)


def _paged(command: CliProcessCommand, rows: list) -> tuple:
    page = _int_arg(command, "page", 1, 1, 1_000_000)
    size = _int_arg(command, "size", 20, 1, 100)
    return page, size, rows[(page - 1) * size:page * size]


class EventsCatalogProcessor(CliCommandProcessor):
    command = "catalog"
    read_only = True
    description = "Lists the event types the server and its plugins publish, sorted by type"
    required_permissions = [READ]
    parameters = [CliCommandParameterDescriptor("q", "Text in the type or the description", False, "string"), *_PAGE, _JSON]

    def __init__(self, catalog: QdEventCatalog) -> None:
        self._catalog = catalog

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int:
        found = self._catalog.search(_text(command, "q"))
        page, size, items = _paged(command, found)
        if _flag(command, "json"):
            rows = []
            for e in items:
                row = e.to_dict()
                # A type whose audience the caller is not in is listed without its fields (as the route does)
                if not _may_see_fields(row.get("audience")):
                    row.pop("schema", None)
                    row.pop("sample", None)
                rows.append(row)
            out.text(json.dumps({"items": rows, "total": len(found)}, indent=2, ensure_ascii=False))
            return 0
        if not items:
            out.info("No events.")
            return 0
        _clean_table(out, 
            [[e.type, e.group, e.source, _audience_label(e.to_dict().get("audience")), e.description] for e in items],
            [col.code("Type"), col.text("Group"), col.text("Source"), col.code("Audience"), col.text("Description")],
            page={"skip": (page - 1) * size, "take": size}, total=len(found),
        )
        return 0


def _fail(out: CliOutput, text: str) -> int:
    out.error(f"Error: {text}")
    return 1


class EventsPublishProcessor(CliCommandProcessor):
    command = "publish"
    destructive = True
    description = "Publishes an event (events publish <type> [--data <json>]); who receives it is the catalog entry's audience"
    value_required: Optional[bool] = True
    required_permissions = [PUBLISH]
    parameters = [
        CliCommandParameterDescriptor("data", "The event data, a JSON object", False, "string"),
        CliCommandParameterDescriptor("delay", "Deliver after this many seconds (at most 7 days); the event waits in the scheduled events store", False, "number"),
    ]

    def __init__(self, catalog: QdEventCatalog, bus: Callable[[], Optional[QdEventBus]], audit: Optional[Callable[[str, str], None]] = None) -> None:
        self._catalog = catalog
        self._bus = bus
        self._audit = audit

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int:
        positionals = get_positionals(command)
        if not positionals:
            return _fail(out, "usage: events publish <type> [--data <json>]")
        type_ = positionals[0]
        if not _TYPE_RE.match(type_):
            return _fail(out, f"invalid event type: {type_} (namespace:name)")
        data: dict[str, Any] = {}
        raw = (command.args or {}).get("data")
        if raw is not None and raw is not True and raw != "":
            try:
                parsed = json.loads(raw) if isinstance(raw, str) else raw
            except ValueError:
                return _fail(out, "--data is not valid JSON")
            if not isinstance(parsed, dict):
                return _fail(out, "--data must be a JSON object")
            data = parsed
        bus = self._bus()
        if bus is None:
            return _fail(out, "the event bus is not available")
        declared = self._catalog.find(type_)
        if declared is not None and declared.publishable is not True:
            return _fail(out, f"the event type {type_} is reserved: only the {declared.source} plugin publishes it")
        issues = validate_event_data(declared.schema, data) if declared is not None and declared.schema else []
        if issues:
            return _fail(out, f"the data does not match {type_}: " + "; ".join(i.message for i in issues))
        too_big = qd_event_limit_problem(type_, data)
        if too_big:
            return _fail(out, f"invalid_event: {too_big}")
        from qodalis_server_abstractions.events import QdEventPublishOptions

        # ``--delay <seconds>`` becomes the absolute time the event is due (contract 28.1)
        raw_delay = (command.args or {}).get("delay")
        seconds: Any = None
        if raw_delay is not None and raw_delay is not True:
            try:
                seconds = float(raw_delay)
            except (TypeError, ValueError):
                seconds = raw_delay
        delay = resolve_event_delay(None, seconds, bus._clock() * 1000)
        if not delay["ok"]:
            return _fail(out, f"{delay['code']}: {delay['message']}")
        id_ = str(uuid.uuid4())
        caller = get_qd_caller()
        if delay.get("notBefore"):
            try:
                await bus.publish_checked(type_, data, None, options=QdEventPublishOptions(
                    source="manual", id=id_, not_before=delay["notBefore"], requested_by=caller.user_name if caller is not None and caller.user_name else None,
                ))
            except QdEventScheduleError as err:
                return _fail(out, f"{err.code}: {err}")
            self._note("events.publish", f"{type_} {id_} notBefore={delay['notBefore']}")
            out.success(f"Scheduled {type_} for {delay['notBefore']}.")
            return 0
        await bus.publish(type_, data, None, options=QdEventPublishOptions(source="manual", id=id_))
        self._note("events.publish", f"{type_} {id_}")
        out.success(f"Published {type_}.")
        return 0

    def _note(self, event: str, details: str) -> None:
        if self._audit:
            self._audit(event, details)


class EventsListProcessor(CliCommandProcessor):
    command = "list"
    read_only = True
    description = "The events this server saw last (up to 1,000), newest first, for what the caller may see"
    required_permissions = [READ]
    parameters = [
        CliCommandParameterDescriptor("type", "An event type, `ns:*` or `*`", False, "string"),
        CliCommandParameterDescriptor("q", "Text in the type or the source", False, "string"),
        CliCommandParameterDescriptor("correlation", "Only events of this correlation id", False, "string"),
        *_PAGE, _JSON,
    ]

    def __init__(self, catalog: QdEventCatalog, bus: Callable[[], Optional[QdEventBus]]) -> None:
        self._catalog = catalog
        self._bus = bus

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int:
        bus = self._bus()
        if bus is None:
            return _fail(out, "the event bus is not available")
        type_, q, correlation = _text(command, "type"), (_text(command, "q") or "").lower(), _text(command, "correlation")
        admin = _holds(ADMIN)
        found = [
            e for e in reversed(bus.history())
            if (not type_ or qd_event_pattern_matches(e.type, type_)) and (not correlation or e.correlation_id == correlation)
            and (not q or q in f"{e.type} {e.source}".lower()) and _visible_to(e)
        ]
        page, size, chosen = _paged(command, found)
        rows = []
        for e in chosen:
            entry = self._catalog.find(e.type)
            rows.append({**e.to_dict(), "data": e.data if admin else limit_wire_data(entry.schema if entry else None, e.data)})
        for row in rows:
            row.pop("audience", None)
            row.pop("local", None)
        if _flag(command, "json"):
            out.text(json.dumps({"items": rows, "total": len(found)}, indent=2, ensure_ascii=False, default=str))
            return 0
        if not rows:
            out.info("No events.")
            return 0
        _clean_table(out, 
            [[r["timestamp"], r["type"], r["source"], _printable(json.dumps(r["data"], default=str))[:120]] for r in rows],
            [col.text("Time"), col.code("Type"), col.text("Source"), col.text("Data")],
            page={"skip": (page - 1) * size, "take": size}, total=len(found),
        )
        return 0


class EventsTailProcessor(CliCommandProcessor, ICliStreamCommandProcessor):
    command = "tail"
    read_only = True
    description = "Prints events as they happen, until stopped (events tail [pattern...]; default every event the caller may see)"
    value_required: Optional[bool] = False
    required_permissions = [READ]

    #: How often the tailing caller is resolved again (seconds), and again on every user, group, token and session event: a session that ended, a user disabled or a permission removed reaches the stream by then.
    refresh_seconds = 60.0

    def __init__(self, catalog: QdEventCatalog, bus: Callable[[], Optional[QdEventBus]], revalidate: Optional[Callable[[], Optional[Callable[[Any], Any]]]] = None) -> None:
        self._catalog = catalog
        self._bus = bus
        self._revalidate = revalidate

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int:
        out.info("events tail streams: run it from a terminal that supports streaming")
        return 0

    async def handle_stream_async(self, command: CliProcessCommand, emit: Callable[[dict], None], cancellation_event: Optional[asyncio.Event] = None) -> int:
        bus = self._bus()
        if bus is None:
            emit({"type": "text", "value": "Error: the event bus is not available"})
            return 1
        patterns = get_positionals(command) or ["*"]
        if len(patterns) > MAX_TAIL_PATTERNS:
            emit({"type": "text", "value": f"Error: at most {MAX_TAIL_PATTERNS} patterns"})
            return 1
        # Who is tailing is fixed now: a handler runs in the publisher's context (or the transport's), so the ambient caller at delivery is someone else
        tailer = get_qd_caller()
        admin = _holds(ADMIN)
        auth = command_auth.get()
        state = {"tailer": tailer, "admin": admin}

        def handler(event: QdEvent) -> None:
            tailer, admin = state["tailer"], state["admin"]
            if not _visible_to(event, tailer, anonymous=tailer is None):
                return
            entry = self._catalog.find(event.type)
            data = event.data if admin else limit_wire_data(entry.schema if entry else None, event.data)
            emit({"type": "text", "value": _printable(f"{event.timestamp} {event.type} [{event.source}] {json.dumps(data, default=str)}")})

        offs = [_unlisted(bus)(p, handler) for p in patterns]
        stop = cancellation_event if cancellation_event is not None else asyncio.Event()
        revalidate = self._revalidate() if self._revalidate else None

        async def resolve_again() -> bool:
            """Resolves the caller again: the stream follows its permissions as they are now and ends with its session.  False when it ended."""
            try:
                fresh = await revalidate(auth)  # type: ignore[misc]
            except Exception:  # noqa: BLE001 - a store that fails is tried again next time
                return True
            if fresh is None:
                emit({"type": "text", "value": "Error: the session ended"})
                stop.set()
                return False
            apply(fresh)
            return True

        def apply(fresh: Any) -> None:
            user = getattr(fresh, "user", None)
            state["tailer"] = QdCaller(user_id=getattr(user, "id", None) or (tailer.user_id if tailer else ""), user_name=getattr(user, "name", "") or (tailer.user_name if tailer else ""),
                                        permissions=list(getattr(fresh, "permissions", None) or []), session_id=tailer.session_id if tailer else None)
            state["admin"] = has_qd_permission(state["tailer"].permissions, ADMIN)

        async def every() -> None:
            while True:
                await asyncio.sleep(self.refresh_seconds)
                if not await resolve_again():
                    return

        def on_change(event: QdEvent) -> None:
            asyncio.ensure_future(resolve_again())

        active = revalidate is not None and auth is not None
        refresher = asyncio.ensure_future(every()) if active else None
        changes = [_unlisted(bus)(p, on_change) for p in ("user:*", "group:*", "token:*", "session:*")] if active else []
        try:
            await stop.wait()
        finally:
            if refresher is not None:
                refresher.cancel()
            for off in [*offs, *changes]:
                off()
        return 0


class EventsTransportProcessor(CliCommandProcessor):
    command = "transport"
    read_only = True
    description = "The events transport and its groups: pending, in flight and dead letters"
    required_permissions = [READ]
    parameters = [_JSON]

    def __init__(self, bus: Callable[[], Optional[QdEventBus]]) -> None:
        self._bus = bus

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int:
        bus = self._bus()
        if bus is None:
            return _fail(out, "the event bus is not available")
        stats = await bus.transport_stats()
        if _flag(command, "json"):
            body = {"name": stats.name, "durable": stats.durable, "instanceId": bus.instance_id, **({"instances": stats.instances} if stats.instances is not None else {}), "groups": [g.to_dict() for g in stats.groups]}
            out.text(json.dumps(body, indent=2))
            return 0
        extra = f", {stats.instances} instance(s)" if stats.instances is not None else ""
        out.info(f"Transport {stats.name} ({'durable' if stats.durable else 'not durable'}), instance {bus.instance_id}{extra}")
        if stats.groups:
            _clean_table(out, 
                [[g.group, g.pattern, g.source, g.pending, g.in_flight, g.dead, g.last_delivered_at or ""] for g in stats.groups],
                [col.code("Group"), col.code("Pattern"), col.text("Plugin"), col.number("Pending"), col.number("In flight"), col.number("Dead"), col.text("Last delivery")],
            )
        return 0


class EventsConnectionsProcessor(CliCommandProcessor):
    command = "connections"
    read_only = True
    description = "The open events sockets: protocol, user, address, subscriptions, frames sent and events dropped"
    required_permissions = [ADMIN]
    parameters = [*_PAGE, _JSON]

    def __init__(self, connections: Callable[[], list]) -> None:
        self._connections = connections

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int:
        found = sorted(self._connections(), key=lambda c: c["connectedAt"], reverse=True)
        page, size, items = _paged(command, found)
        if _flag(command, "json"):
            out.text(json.dumps({"items": items, "total": len(found)}, indent=2))
            return 0
        if not items:
            out.info("No connections.")
            return 0
        _clean_table(out, 
            [[c["id"], c["connectedAt"], f"v{c['protocol']}", _printable(c.get("userName", "")), _printable(c["address"]), c["subscriptions"], c["sent"], c["dropped"]] for c in items],
            [col.code("Id"), col.text("Connected"), col.text("Protocol"), col.text("User"), col.text("Address"), col.number("Subs"), col.number("Sent"), col.number("Dropped")],
            page={"skip": (page - 1) * size, "take": size}, total=len(found),
        )
        return 0


class EventsSubscribersProcessor(CliCommandProcessor):
    command = "subscribers"
    read_only = True
    description = "Who reacts to events: flows, jobs, handlers and sockets (events subscribers [--type <type>] [--kind <kind>])"
    required_permissions = [ADMIN]
    parameters = [
        CliCommandParameterDescriptor("type", "Only what reacts to this event type", False, "string"),
        CliCommandParameterDescriptor("kind", "flow, flow-wait, job, handler or socket", False, "string"),
        CliCommandParameterDescriptor("q", "Text in the pattern, title, id, source or group", False, "string"),
        CliCommandParameterDescriptor("page", "Page, from 1", False, "number", None, 1),
        CliCommandParameterDescriptor("size", "Rows per page (1 to 500)", False, "number", None, 20),
        _JSON,
    ]

    def __init__(self, subscribers: Any) -> None:
        self._subscribers = subscribers

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int:
        page = _int_arg(command, "page", 1, 1, 1_000_000)
        size = _int_arg(command, "size", 20, 1, 500)
        entries, incomplete = await self._subscribers.collect()
        result = query_event_subscribers(
            entries, {"type": _text(command, "type"), "kind": _text(command, "kind"), "q": _text(command, "q"), "page": page, "size": size}, _holds,
        )
        if _flag(command, "json"):
            out.text(json.dumps({**result, **({"incomplete": True} if incomplete else {})}, indent=2))
            return 0
        if not result["items"]:
            out.info("No subscribers.")
        else:
            _clean_table(out, 
                [[s["kind"], s["pattern"], _printable(s.get("title") or s.get("id") or s.get("group") or ""), s["source"], s.get("count", "")] for s in result["items"]],
                [col.text("Kind"), col.code("Pattern"), col.text("Title"), col.text("Source"), col.number("Count")],
                page={"skip": (page - 1) * size, "take": size}, total=result["total"],
            )
        if incomplete:
            out.warning("Incomplete: a plugin did not answer in time or failed.")
        return 0


class EventsStatsProcessor(CliCommandProcessor):
    command = "stats"
    read_only = True
    description = "Numbers of the events: totals, the busiest types and subscribers (events stats [--type <type>] [--subscriber <key>])"
    required_permissions = [ADMIN]
    parameters = [
        CliCommandParameterDescriptor("type", "The numbers of one event type", False, "string"),
        CliCommandParameterDescriptor("subscriber", "The numbers of one subscriber (its key, from `events subscribers --json`)", False, "string"),
        CliCommandParameterDescriptor("top", "Rows of each table (1 to 100)", False, "number", None, 10),
        _JSON,
    ]

    def __init__(self, bus: Callable[[], Optional[QdEventBus]], subscribers: Any, connections: Callable[[], list], declared: Callable[[str], bool],
                 copies: Optional[Callable[[], Any]] = None) -> None:
        self._bus = bus
        self._subscribers = subscribers
        self._connections = connections
        self._declared = declared
        #: The copies service (contract 29.1): the numbers are added over the copies.
        self._copies = copies

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int:
        bus = self._bus()
        if bus is None:
            return _fail(out, "the events are not running")
        ctx = StatsContext(bus, self._subscribers, _holds, lambda: len(self._connections()), self._declared, copies=self._copies() if self._copies else None)
        type_, subscriber, top = _text(command, "type"), _text(command, "subscriber"), _int_arg(command, "top", 10, 1, 100)
        try:
            if type_:
                answer = await event_type_stats(ctx, type_)
            elif subscriber:
                answer = await event_subscriber_stats(ctx, subscriber)
            else:
                answer = await event_stats(ctx, {"types": top, "subscribers": top})
        except StatsLookupError as err:
            return _fail(out, str(err))
        if _flag(command, "json"):
            out.text(json.dumps(answer, indent=2, ensure_ascii=False))
            return 0
        if not answer["enabled"]:
            out.info("The event numbers are off (QD_EVENT_STATS=0).")
            return 0
        if "points" in answer and "type" in answer:
            _clean_table(out, [[answer["type"], answer["published"], answer["delivered"], answer["rate"], answer.get("lastPublishedAt", "")]],
                      [col.code("Type"), col.number("Published"), col.number("Delivered"), col.number("Per second"), col.text("Last published")])
        elif "points" in answer:
            _clean_table(out, 
                [[answer["key"], answer["kind"], answer["delivered"], answer["failed"], answer["retried"], answer["deadLettered"], answer["pending"],
                  answer["inFlight"], answer["dead"], answer["rate"]]],
                [col.code("Key"), col.text("Kind"), col.number("Delivered"), col.number("Failed"), col.number("Retried"), col.number("Dead lettered"),
                 col.number("Pending"), col.number("In flight"), col.number("Dead"), col.number("Per second")],
            )
            if answer.get("lastError"):
                when = f" ({answer['lastFailedAt']})" if answer.get("lastFailedAt") else ""
                out.warning(f"Last error{when}: {_printable(answer['lastError'])}")
        else:
            t = answer["totals"]
            _clean_table(out, 
                [[t["published"], t["delivered"], t["failed"], t["pending"], t["inFlight"], t["dead"], t["socketsSent"], t["socketsDropped"], t["connections"],
                  t["rates"]["published"], t["rates"]["delivered"], t["rates"]["failed"]]],
                [col.number("Published"), col.number("Delivered"), col.number("Failed"), col.number("Pending"), col.number("In flight"), col.number("Dead"),
                 col.number("Sockets sent"), col.number("Sockets dropped"), col.number("Connections"), col.number("Pub/s"), col.number("Del/s"), col.number("Fail/s")],
            )
            if answer["types"]:
                _clean_table(out, [[r["type"], r["published"], r["delivered"], r["rate"]] for r in answer["types"]],
                          [col.code("Type"), col.number("Published"), col.number("Delivered"), col.number("Per second")])
            if answer["subscribers"]:
                _clean_table(out, 
                    [[r["key"], _printable(r.get("title", "")), r["delivered"], r["failed"], r["pending"], r["dead"], r["rate"]] for r in answer["subscribers"]],
                    [col.code("Subscriber"), col.text("Title"), col.number("Delivered"), col.number("Failed"), col.number("Pending"), col.number("Dead"), col.number("Per second")],
                )
            n = answer["instances"]
            out.info(f"Counting since {answer['since']} on this copy ({n} cop{'y' if n == 1 else 'ies'} in all).")
        return 0


class EventsTypesProcessor(CliCommandProcessor):
    command = "types"
    destructive = True
    description = "Custom event types: events types [add|update|remove <type>]"
    required_permissions = [READ]
    value_required: Optional[bool] = False
    parameters = [
        CliCommandParameterDescriptor("description", "What the event means", False, "string"),
        CliCommandParameterDescriptor("audience", "internal, authenticated, or a permission such as orders:read", False, "string"),
        CliCommandParameterDescriptor("schema", 'A JSON schema: {"type":"object","properties":{"id":{"type":"string"}}}', False, "string"),
        CliCommandParameterDescriptor("yes", "Confirm a removal", False, "boolean", ["y"]),
        _JSON,
    ]

    def __init__(self, custom: CustomEventTypes) -> None:
        self._custom = custom

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int:
        positionals = get_positionals(command)
        action = positionals[0] if positionals else None
        type_ = positionals[1] if len(positionals) > 1 else None
        if not action:
            caller = get_qd_caller()
            items = []
            for e in self._custom.list():
                row = e.to_dict()
                if caller is not None and not has_qd_permission(caller.permissions, ADMIN):
                    spec = row.get("audience")
                    principal = QdEventPrincipal(can=lambda p: has_qd_permission(caller.permissions, p), user_id=caller.user_id)
                    from ..controllers.events_controller import _resolve_spec

                    if not audience_allows(_resolve_spec(spec), principal, True):
                        row.pop("schema", None)
                        row.pop("sample", None)
                items.append(row)
            if _flag(command, "json"):
                out.text(json.dumps({"items": items, "total": len(items)}, indent=2))
                return 0
            if not items:
                out.info("No custom event types.")
                return 0
            _clean_table(out, [[r["type"], _audience_label(r.get("audience")), r["description"]] for r in items], [col.code("Type"), col.code("Audience"), col.text("Description")])
            return 0
        if not _holds(ADMIN):
            return _fail(out, f"forbidden: missing permission {ADMIN}")
        if action not in ("add", "update", "remove") or not type_:
            return _fail(out, "usage: events types [add|update|remove <type>]")
        caller = get_qd_caller()
        actor = caller.user_name if caller is not None and caller.user_name else "terminal"
        try:
            if action == "remove":
                if not _flag(command, "yes"):
                    return _fail(out, f"this removes {type_}: add --yes to confirm")
                await self._custom.remove(type_, actor)
                out.success(f"Removed {type_}.")
                return 0
            body: dict[str, Any] = {"type": type_, "description": _text(command, "description"), "audience": _text(command, "audience") or "internal"}
            raw_schema = (command.args or {}).get("schema")
            if isinstance(raw_schema, str):
                try:
                    body["schema"] = json.loads(raw_schema)
                except ValueError:
                    return _fail(out, "--schema is not valid JSON")
            if action == "add":
                await self._custom.create(body, actor)
            else:
                await self._custom.update(type_, body, actor)
            out.success(f"{'Added' if action == 'add' else 'Updated'} {type_}.")
            return 0
        except CustomTypeError as err:
            more = f": {'; '.join(i['message'] for i in err.issues)}" if err.issues else ""
            return _fail(out, f"{err}{more}")


class EventsDeadLettersProcessor(CliCommandProcessor):
    command = "dead-letters"
    read_only = True
    description = "The dead letters of a group: events its handlers failed on"
    required_permissions = [ADMIN]
    parameters = [_GROUP, *_PAGE, _JSON]

    def __init__(self, bus: Callable[[], Optional[QdEventBus]]) -> None:
        self._bus = bus

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int:
        bus = self._bus()
        group = _text(command, "group")
        if bus is None:
            return _fail(out, "the event bus is not available")
        if not group:
            return _fail(out, "--group is required")
        if not any(g.group == group for g in (await bus.transport_stats()).groups):
            return _fail(out, f"unknown group {group}")
        page = _int_arg(command, "page", 1, 1, 1_000_000)
        size = _int_arg(command, "size", 20, 1, 100)
        letters, total = await bus.dead_letters(group, page, size)
        if _flag(command, "json"):
            out.text(json.dumps({"items": [d.to_dict() for d in letters], "total": total}, indent=2, default=str))
            return 0
        if not letters:
            out.info("No dead letters.")
            return 0
        _clean_table(out, 
            [[d.id, d.event.type, d.attempts, d.failed_at, _printable(d.error)[:100]] for d in letters],
            [col.code("Id"), col.code("Type"), col.number("Attempts"), col.text("Failed"), col.text("Error")],
            page={"skip": (page - 1) * size, "take": size}, total=total,
        )
        return 0


class EventsDeadLetterActionProcessor(CliCommandProcessor):
    """``events replay|discard --group <g> (--id <id>... | --all)``: ``events:operate`` like ``events group``, refused for an anonymous caller of a server without
    sign-in, a system group needs ``--confirm``, at most 500 ids a call, audited (contract 32).  ``--all`` is the group's replay-all / discard-all."""

    required_permissions = [OPERATE]
    parameters = [
        _GROUP,
        CliCommandParameterDescriptor("id", "A dead letter id (repeat for several, at most 500)", False, "string"),
        CliCommandParameterDescriptor("all", "Every dead letter of the group (500 a call, see --before)", False, "boolean"),
        CliCommandParameterDescriptor("yes", "Confirm (discard)", False, "boolean", ["y"]),
        CliCommandParameterDescriptor("confirm", "The group name again: a system group (flows, jobs, identity) needs it", False, "string"),
        CliCommandParameterDescriptor("before", "--all: the time a repeated run began (printed when more are left)", False, "string"),
    ]

    def __init__(self, action: str, description: str, bus: Callable[[], Optional[QdEventBus]], audit: Optional[Callable[[str, str], None]] = None,
                 anonymous_allowed: Optional[Callable[[], bool]] = None) -> None:
        self._action = action
        self._description = description
        self._bus = bus
        self._audit = audit
        self._anonymous_allowed = anonymous_allowed
        if action == "discard":
            self.destructive = True

    @property
    def command(self) -> str:  # type: ignore[override]
        return self._action

    @property
    def description(self) -> str:  # type: ignore[override]
        return self._description

    def _note(self, details: str) -> None:
        if self._audit:
            self._audit(f"events.{self._action}", details)

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int:
        bus = self._bus()
        group = _text(command, "group")
        if bus is None:
            return _fail(out, "the event bus is not available")
        if not group:
            return _fail(out, "--group is required")
        shown = _printable(group)[:200]
        refusal = _anonymous_operate_refusal(self._anonymous_allowed)
        if refusal:
            self._note(f"{shown} refused forbidden")
            return _fail(out, refusal)
        ids = _many(command, "id")
        every = _flag(command, "all")
        if not ids and not every:
            return _fail(out, "one of --id and --all is required")
        if self._action == "discard" and not _flag(command, "yes"):
            return _fail(out, f"this deletes dead letters of {shown}: add --yes to confirm")
        confirm = _text(command, "confirm")
        verb = "Replayed" if self._action == "replay" else "Discarded"
        try:
            if ids:
                count = await bus.act_on_dead_letters(group, self._action, ids, confirm)
                out.success(f"{verb} {count} dead letter(s) of {shown}.")
                audit = str(count)
            else:
                done = await bus.act_on_all_dead_letters(group, self._action, confirm, _text(command, "before"))
                more = f"; more are left: run it again with --before {done['before']}" if done["more"] else ""
                out.success(f"{verb} {done['count']} dead letter(s) of {shown}{more}.")
                audit = f"{done['count']}{'+' if done['more'] else ''}"
            self._note(f"{shown} {audit}")
            return 0
        except QdEventGroupError as err:
            self._note(f"{shown} refused {err.code}")
            return _fail(out, f"{err.code}: {err}")
        except Exception as err:  # noqa: BLE001
            self._note(f"{shown} failed {_printable(err)[:200]}")
            raise


class EventsGroupsProcessor(CliCommandProcessor):
    """The queues: the groups with their state, depth and limits (contract 28.3)."""

    command = "groups"
    read_only = True
    description = "The event groups, which are the queues: state, depth and limits"
    required_permissions = [ADMIN]
    parameters = [CliCommandParameterDescriptor("q", "Text in the group, pattern or title", False, "string"), *_PAGE, _JSON]

    def __init__(self, bus: Callable[[], Optional[QdEventBus]]) -> None:
        self._bus = bus

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int:
        bus = self._bus()
        if bus is None:
            return _fail(out, "the event bus is not available")
        q = (_text(command, "q") or "").lower()
        page = _int_arg(command, "page", 1, 1, 1_000_000)
        size = _int_arg(command, "size", 20, 1, 100)
        every = sorted(
            (g for g in await bus.list_groups() if not q or q in f"{g['group']} {g['pattern']} {g.get('title', '')} {g['source']}".lower()),
            key=lambda g: g["group"],
        )
        items = every[(page - 1) * size:page * size]
        if _flag(command, "json"):
            out.text(json.dumps({"items": items, "total": len(every)}, indent=2, ensure_ascii=False))
            return 0
        if not items:
            out.info("No groups.")
            return 0
        _clean_table(
            out,
            [[g["group"], g["pattern"], g["state"] + (" (this copy only)" if g["state"] == "paused" and not g["durable"] else ""), g["pending"], g["inFlight"], g["dead"],
              g.get("ratePerSecond", ""), g["parallel"], "system" if g.get("system") else ""] for g in items],
            [col.code("Group"), col.code("Pattern"), col.text("State"), col.number("Pending"), col.number("In flight"), col.number("Dead"), col.number("Rate /s"),
             col.number("Parallel"), col.text("")],
            page={"skip": (page - 1) * size, "take": size}, total=len(every),
        )
        return 0


class EventsGroupActionProcessor(CliCommandProcessor):
    """``events group pause|resume|purge|replay-all|discard-all <group> [--confirm <group>]`` (``events:operate``; a system group needs its name in ``--confirm``)."""

    value_required: Optional[bool] = True
    required_permissions = [OPERATE]
    parameters = [
        CliCommandParameterDescriptor("confirm", "The group name again: a system group (flows, jobs, identity) needs it", False, "string"),
        CliCommandParameterDescriptor("before", "replay-all and discard-all: the time a repeated run began (printed when more are left)", False, "string"),
    ]

    def __init__(self, action: str, description: str, bus: Callable[[], Optional[QdEventBus]], audit: Optional[Callable[[str, str], None]] = None,
                 anonymous_allowed: Optional[Callable[[], bool]] = None) -> None:
        self._action = action
        self._description = description
        self._bus = bus
        self._audit = audit
        self._anonymous_allowed = anonymous_allowed
        if action in ("purge", "discard-all"):
            self.destructive = True

    @property
    def command(self) -> str:  # type: ignore[override]
        return self._action

    @property
    def description(self) -> str:  # type: ignore[override]
        return self._description

    def _note(self, details: str) -> None:
        if self._audit:
            self._audit(f"events.group.{self._action}", details)

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int:
        bus = self._bus()
        if bus is None:
            return _fail(out, "the event bus is not available")
        positionals = get_positionals(command)
        group = positionals[0] if positionals else None
        if not group:
            return _fail(out, f"usage: events group {self._action} <group> [--confirm <group>]")
        refusal = _anonymous_operate_refusal(self._anonymous_allowed)
        if refusal:
            self._note(f"{_printable(group)[:200]} refused forbidden")
            return _fail(out, refusal)
        confirm = _text(command, "confirm")
        try:
            if self._action in ("pause", "resume"):
                info = await bus.require_group(group)
                done = await bus.set_group_state(group, "paused" if self._action == "pause" else "running", confirm)
                suffix = " (on this copy only, until it restarts)" if done["state"] == "paused" and not done["durable"] else ""
                out.success(f"{group} is {'paused' if done['state'] == 'paused' else 'running'}{suffix}.")
                if done["state"] == "paused" and info.get("pauseEffect"):
                    out.warning(info["pauseEffect"])
                audit = f"{done['previous']} -> {done['state']}"
            elif self._action == "purge":
                purged = await bus.purge_group(group, confirm)
                out.success(f"Purged {purged['purged']} pending event(s) of {group}.")
                audit = str(purged["purged"])
            else:
                action = "replay" if self._action == "replay-all" else "discard"
                done = await bus.act_on_all_dead_letters(group, action, confirm, _text(command, "before"))
                more = f"; more are left: run it again with --before {done['before']}" if done["more"] else ""
                out.success(f"{'Replayed' if action == 'replay' else 'Discarded'} {done['count']} dead letter(s) of {group}{more}.")
                audit = f"{done['count']}{'+' if done['more'] else ''}"
            self._note(f"{group} {audit}")
            return 0
        except QdEventGroupError as err:
            # Every attempt leaves an entry (contract 30)
            self._note(f"{group} refused {err.code}")
            return _fail(out, f"{err.code}: {err}")
        except Exception as err:  # noqa: BLE001
            self._note(f"{group} failed {_printable(err)[:200]}")
            raise


class EventsGroupProcessor(CliCommandProcessor):
    command = "group"
    description = "Operate an event group: pause, resume, purge, replay-all, discard-all (events group <action> <group>)"

    def __init__(self, bus: Callable[[], Optional[QdEventBus]], audit: Optional[Callable[[str, str], None]] = None,
                 anonymous_allowed: Optional[Callable[[], bool]] = None) -> None:
        self._processors: list[ICliCommandProcessor] = [
            EventsGroupActionProcessor("pause", "Stops a group from starting new deliveries; what runs finishes", bus, audit, anonymous_allowed),
            EventsGroupActionProcessor("resume", "Lets a paused group start deliveries again", bus, audit, anonymous_allowed),
            EventsGroupActionProcessor("purge", "Drops a group's pending deliveries (not the ones in flight, the dead letters or the events)", bus, audit, anonymous_allowed),
            EventsGroupActionProcessor("replay-all", "Puts up to 500 dead letters of a group back for delivery", bus, audit, anonymous_allowed),
            EventsGroupActionProcessor("discard-all", "Deletes up to 500 dead letters of a group", bus, audit, anonymous_allowed),
        ]

    @property
    def processors(self) -> list[ICliCommandProcessor]:
        return self._processors

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int:
        out.info("events group pause|resume|purge|replay-all|discard-all <group> [--confirm <group>]")
        return 0


def _anonymous_operate_refusal(allowed: Optional[Callable[[], bool]]) -> Optional[str]:
    """``events:operate`` is one of the permissions an anonymous caller of an unprotected server does not have (contract 30)."""
    if get_qd_caller() is None and allowed is not None and not allowed():
        return anonymous_admin_refused(OPERATE)
    return None


class EventsScheduledProcessor(CliCommandProcessor):
    """The delayed events waiting for their time (contract 28.1)."""

    command = "scheduled"
    read_only = True
    description = "The delayed events waiting for their time (events scheduled [--type <pattern>])"
    required_permissions = [ADMIN]
    parameters = [CliCommandParameterDescriptor("type", "An event type, `ns:*` or `*`", False, "string"), *_PAGE, _JSON]

    def __init__(self, catalog: QdEventCatalog, bus: Callable[[], Optional[QdEventBus]]) -> None:
        self._catalog = catalog
        self._bus = bus

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int:
        bus = self._bus()
        if bus is None:
            return _fail(out, "the event bus is not available")
        page = _int_arg(command, "page", 1, 1, 1_000_000)
        size = _int_arg(command, "size", 20, 1, 100)
        # An administrator sees every scheduled event (contract 32): no row is filtered and the list is one paged query
        items, total = await bus.list_scheduled(_text(command, "type"), page, size)
        shown = []
        for e in items:
            row: dict[str, Any] = {"id": e.id, "type": e.type, "source": e.source, "notBefore": e.not_before, "requestedAt": e.requested_at}
            if e.requested_by:
                row["requestedBy"] = e.requested_by
            row["data"] = e.data
            shown.append(row)
        if _flag(command, "json"):
            out.text(json.dumps({"items": shown, "total": total}, indent=2, ensure_ascii=False, default=str))
            return 0
        if not shown:
            out.info("Nothing is scheduled.")
            return 0
        _clean_table(
            out, [[e["id"], e["type"], e["notBefore"], e["requestedAt"], e["source"]] for e in shown],
            [col.code("Id"), col.code("Type"), col.text("Due"), col.text("Asked"), col.text("Source")],
            page={"skip": (page - 1) * size, "take": size}, total=total,
        )
        return 0


def _scheduled_visible(e: Any) -> bool:
    audience = QdEventAudience.from_dict(e.audience)
    return _visible_to(QdEvent(type=e.type, timestamp=e.requested_at, audience=audience))


class EventsCancelProcessor(CliCommandProcessor):
    command = "cancel"
    destructive = True
    description = "Cancels a scheduled event (events cancel <id>)"
    value_required: Optional[bool] = True
    required_permissions = [OPERATE]

    def __init__(self, bus: Callable[[], Optional[QdEventBus]], audit: Optional[Callable[[str, str], None]] = None,
                 anonymous_allowed: Optional[Callable[[], bool]] = None) -> None:
        self._bus = bus
        self._audit = audit
        self._anonymous_allowed = anonymous_allowed

    def _note(self, details: str) -> None:
        if self._audit:
            self._audit("events.scheduled.cancel", details)

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int:
        bus = self._bus()
        if bus is None:
            return _fail(out, "the event bus is not available")
        positionals = get_positionals(command)
        id_ = positionals[0] if positionals else None
        if not id_:
            return _fail(out, "usage: events cancel <id>")
        refusal = _anonymous_operate_refusal(self._anonymous_allowed)
        if refusal:
            self._note(f"{_printable(id_)[:64]} refused forbidden")
            return _fail(out, refusal)
        row = await bus.find_scheduled(id_)
        # Cancelling needs that the caller could see the row (contract 30)
        if row is None or not (_holds(ADMIN) or _scheduled_visible(row)) or not await bus.cancel_scheduled(id_):
            self._note(f"{_printable(id_)[:64]} refused unknown_scheduled")
            return _fail(out, f"no scheduled event {id_} (it may have gone out already)")
        self._note(id_)
        out.success(f"Cancelled {id_}.")
        return 0


class CliEventsCommandProcessor(CliCommandProcessor):
    """The ``events`` command (see the module's docstring)."""

    command = "events"
    description = "Server events: the catalog, history, publishing, the transport and its dead letters"
    module = "events"
    icon = "📣"

    def __init__(
        self, catalog: QdEventCatalog, bus: Callable[[], Optional[QdEventBus]],
        custom: Optional[CustomEventTypes] = None, connections: Optional[Callable[[], list]] = None,
        revalidate: Optional[Callable[[], Optional[Callable[[Any], Any]]]] = None, subscribers: Any = None,
        audit: Optional[Callable[[str, str], None]] = None, anonymous_allowed: Optional[Callable[[], bool]] = None,
        copies: Optional[Callable[[], Any]] = None,
    ) -> None:
        self._list = EventsCatalogProcessor(catalog)
        processors: list[ICliCommandProcessor] = [
            self._list, EventsPublishProcessor(catalog, bus, audit), EventsListProcessor(catalog, bus), EventsTailProcessor(catalog, bus, revalidate),
            EventsTransportProcessor(bus), EventsConnectionsProcessor(connections or (lambda: [])),
        ]
        if subscribers is not None:
            processors.append(EventsSubscribersProcessor(subscribers))
            processors.append(EventsStatsProcessor(bus, subscribers, connections or (lambda: []), lambda type_: catalog.find(type_) is not None, copies))
        if custom is not None:
            processors.append(EventsTypesProcessor(custom))
        processors += [
            EventsDeadLettersProcessor(bus),
            EventsDeadLetterActionProcessor("replay", "Puts dead letters of a group back for delivery (--id <id>... or --all)", bus, audit, anonymous_allowed),
            EventsDeadLetterActionProcessor("discard", "Deletes dead letters of a group (--id <id>... or --all, with --yes)", bus, audit, anonymous_allowed),
            EventsGroupsProcessor(bus), EventsGroupProcessor(bus, audit, anonymous_allowed), EventsScheduledProcessor(catalog, bus),
            EventsCancelProcessor(bus, audit, anonymous_allowed),
        ]
        self._processors = processors

    @property
    def processors(self) -> list[ICliCommandProcessor]:
        return self._processors

    @property
    def parameters(self) -> list[Any]:
        return self._list.parameters

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int:
        """Without a sub-command: the catalog (the root has no permission of its own, so it is checked here)."""
        caller = get_qd_caller()
        if caller is not None and not has_qd_permission(caller.permissions, READ):
            out.error(f"Error: forbidden: missing permission {READ}")
            return 1
        return await self._list.handle_output(command, out)
