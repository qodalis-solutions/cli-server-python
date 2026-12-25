"""``events``: the catalog, history, publishing, tailing, transport, connections, custom types and dead letters.  Reading needs ``events:read``,
``publish`` needs ``events:publish``, connections, type changes, dead letters, replay and discard need ``events:admin``."""

from __future__ import annotations

import asyncio
import json
import re
from typing import Any, Callable, Optional

from qodalis_cli_server_abstractions import (
    CliCommandParameterDescriptor,
    CliCommandProcessor,
    CliOutput,
    CliProcessCommand,
    ICliCommandProcessor,
    ICliStreamCommandProcessor,
    col,
    get_positionals,
)
from qodalis_cli_server_abstractions.cli_caller import CliCaller
from qodalis_cli_server_abstractions.config import has_cli_permission
from qodalis_cli_server_abstractions.events import (
    CliEvent,
    CliEventAudience,
    CliEventPrincipal,
    audience_allows,
    cli_event_limit_problem,
    cli_event_pattern_matches,
    limit_wire_data,
    query_event_subscribers,
    validate_event_data,
)

from ..events import CliEventCatalog
from ..events.custom_types import CustomEventTypes, CustomTypeError
from ..events.stats_api import StatsContext, StatsLookupError, event_stats, event_subscriber_stats, event_type_stats
from ..services.cli_command_executor_service import command_auth, get_cli_caller
from ..services.cli_event_bus import CliEventBus

READ = "events:read"
PUBLISH = "events:publish"
ADMIN = "events:admin"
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
    caller = get_cli_caller()
    return caller is None or has_cli_permission(caller.permissions, permission)


def _audience_label(a: Any) -> str:
    if isinstance(a, str):
        return a
    if isinstance(a, dict):
        return " or ".join(x for x in [a.get("permission"), "user" if a.get("user") else ""] if x)
    return ""


def _visible_to(event: CliEvent, caller: Any = None, anonymous: bool = False) -> bool:
    """The events the calling terminal may see: its permissions against each event's audience (events:admin sees all)."""
    caller = caller if caller is not None else (None if anonymous else get_cli_caller())
    if caller is None:
        return not event.audience.internal
    if has_cli_permission(caller.permissions, ADMIN):
        return True
    principal = CliEventPrincipal(can=lambda p: has_cli_permission(caller.permissions, p), user_id=caller.user_id)
    return not event.audience.internal and audience_allows(event.audience, principal, True)


def _may_see_fields(audience: Any) -> bool:
    caller = get_cli_caller()
    if caller is None or has_cli_permission(caller.permissions, ADMIN):
        return True
    from ..controllers.events_controller import _resolve_spec

    principal = CliEventPrincipal(can=lambda p: has_cli_permission(caller.permissions, p), user_id=caller.user_id)
    return audience_allows(_resolve_spec(audience), principal, True)


def _paged(command: CliProcessCommand, rows: list) -> tuple:
    page = _int_arg(command, "page", 1, 1, 1_000_000)
    size = _int_arg(command, "size", 20, 1, 100)
    return page, size, rows[(page - 1) * size:page * size]


class EventsCatalogProcessor(CliCommandProcessor):
    command = "catalog"
    description = "Lists the event types the server and its plugins publish, sorted by type"
    required_permissions = [READ]
    parameters = [CliCommandParameterDescriptor("q", "Text in the type or the description", False, "string"), *_PAGE, _JSON]

    def __init__(self, catalog: CliEventCatalog) -> None:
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
        out.table(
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
    description = "Publishes an event (events publish <type> [--data <json>]); who receives it is the catalog entry's audience"
    value_required: Optional[bool] = True
    required_permissions = [PUBLISH]
    parameters = [CliCommandParameterDescriptor("data", "The event data, a JSON object", False, "string")]

    def __init__(self, catalog: CliEventCatalog, bus: Callable[[], Optional[CliEventBus]]) -> None:
        self._catalog = catalog
        self._bus = bus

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
        too_big = cli_event_limit_problem(type_, data)
        if too_big:
            return _fail(out, f"invalid_event: {too_big}")
        from qodalis_cli_server_abstractions.events import CliEventPublishOptions

        await bus.publish(type_, data, None, options=CliEventPublishOptions(source="manual"))
        out.success(f"Published {type_}.")
        return 0


class EventsListProcessor(CliCommandProcessor):
    command = "list"
    description = "The events this server saw last (up to 1,000), newest first, for what the caller may see"
    required_permissions = [READ]
    parameters = [
        CliCommandParameterDescriptor("type", "An event type, `ns:*` or `*`", False, "string"),
        CliCommandParameterDescriptor("q", "Text in the type or the source", False, "string"),
        CliCommandParameterDescriptor("correlation", "Only events of this correlation id", False, "string"),
        *_PAGE, _JSON,
    ]

    def __init__(self, catalog: CliEventCatalog, bus: Callable[[], Optional[CliEventBus]]) -> None:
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
            if (not type_ or cli_event_pattern_matches(e.type, type_)) and (not correlation or e.correlation_id == correlation)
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
        out.table(
            [[r["timestamp"], r["type"], r["source"], _printable(json.dumps(r["data"], default=str))[:120]] for r in rows],
            [col.text("Time"), col.code("Type"), col.text("Source"), col.text("Data")],
            page={"skip": (page - 1) * size, "take": size}, total=len(found),
        )
        return 0


class EventsTailProcessor(CliCommandProcessor, ICliStreamCommandProcessor):
    command = "tail"
    description = "Prints events as they happen, until stopped (events tail [pattern...]; default every event the caller may see)"
    value_required: Optional[bool] = False
    required_permissions = [READ]

    #: How often the tailing caller is resolved again (seconds), and again on every user, group, token and session event: a session that ended, a user disabled or a permission removed reaches the stream by then.
    refresh_seconds = 60.0

    def __init__(self, catalog: CliEventCatalog, bus: Callable[[], Optional[CliEventBus]], revalidate: Optional[Callable[[], Optional[Callable[[Any], Any]]]] = None) -> None:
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
        tailer = get_cli_caller()
        admin = _holds(ADMIN)
        auth = command_auth.get()
        state = {"tailer": tailer, "admin": admin}

        def handler(event: CliEvent) -> None:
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
            state["tailer"] = CliCaller(user_id=getattr(user, "id", None) or (tailer.user_id if tailer else ""), user_name=getattr(user, "name", "") or (tailer.user_name if tailer else ""),
                                        permissions=list(getattr(fresh, "permissions", None) or []), session_id=tailer.session_id if tailer else None)
            state["admin"] = has_cli_permission(state["tailer"].permissions, ADMIN)

        async def every() -> None:
            while True:
                await asyncio.sleep(self.refresh_seconds)
                if not await resolve_again():
                    return

        def on_change(event: CliEvent) -> None:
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
    description = "The events transport and its groups: pending, in flight and dead letters"
    required_permissions = [READ]
    parameters = [_JSON]

    def __init__(self, bus: Callable[[], Optional[CliEventBus]]) -> None:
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
            out.table(
                [[g.group, g.pattern, g.source, g.pending, g.in_flight, g.dead, g.last_delivered_at or ""] for g in stats.groups],
                [col.code("Group"), col.code("Pattern"), col.text("Plugin"), col.number("Pending"), col.number("In flight"), col.number("Dead"), col.text("Last delivery")],
            )
        return 0


class EventsConnectionsProcessor(CliCommandProcessor):
    command = "connections"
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
        out.table(
            [[c["id"], c["connectedAt"], f"v{c['protocol']}", _printable(c.get("userName", "")), _printable(c["address"]), c["subscriptions"], c["sent"], c["dropped"]] for c in items],
            [col.code("Id"), col.text("Connected"), col.text("Protocol"), col.text("User"), col.text("Address"), col.number("Subs"), col.number("Sent"), col.number("Dropped")],
            page={"skip": (page - 1) * size, "take": size}, total=len(found),
        )
        return 0


class EventsSubscribersProcessor(CliCommandProcessor):
    command = "subscribers"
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
            out.table(
                [[s["kind"], s["pattern"], _printable(s.get("title") or s.get("id") or s.get("group") or ""), s["source"], s.get("count", "")] for s in result["items"]],
                [col.text("Kind"), col.code("Pattern"), col.text("Title"), col.text("Source"), col.number("Count")],
                page={"skip": (page - 1) * size, "take": size}, total=result["total"],
            )
        if incomplete:
            out.warning("Incomplete: a plugin did not answer in time or failed.")
        return 0


class EventsStatsProcessor(CliCommandProcessor):
    command = "stats"
    description = "Numbers of the events: totals, the busiest types and subscribers (events stats [--type <type>] [--subscriber <key>])"
    required_permissions = [ADMIN]
    parameters = [
        CliCommandParameterDescriptor("type", "The numbers of one event type", False, "string"),
        CliCommandParameterDescriptor("subscriber", "The numbers of one subscriber (its key, from `events subscribers --json`)", False, "string"),
        CliCommandParameterDescriptor("top", "Rows of each table (1 to 100)", False, "number", None, 10),
        _JSON,
    ]

    def __init__(self, bus: Callable[[], Optional[CliEventBus]], subscribers: Any, connections: Callable[[], list], declared: Callable[[str], bool]) -> None:
        self._bus = bus
        self._subscribers = subscribers
        self._connections = connections
        self._declared = declared

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int:
        bus = self._bus()
        if bus is None:
            return _fail(out, "the events are not running")
        ctx = StatsContext(bus, self._subscribers, _holds, lambda: len(self._connections()), self._declared)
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
            out.info("The event numbers are off (QCLI_EVENT_STATS=0).")
            return 0
        if "points" in answer and "type" in answer:
            out.table([[answer["type"], answer["published"], answer["delivered"], answer["rate"], answer.get("lastPublishedAt", "")]],
                      [col.code("Type"), col.number("Published"), col.number("Delivered"), col.number("Per second"), col.text("Last published")])
        elif "points" in answer:
            out.table(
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
            out.table(
                [[t["published"], t["delivered"], t["failed"], t["pending"], t["inFlight"], t["dead"], t["socketsSent"], t["socketsDropped"], t["connections"],
                  t["rates"]["published"], t["rates"]["delivered"], t["rates"]["failed"]]],
                [col.number("Published"), col.number("Delivered"), col.number("Failed"), col.number("Pending"), col.number("In flight"), col.number("Dead"),
                 col.number("Sockets sent"), col.number("Sockets dropped"), col.number("Connections"), col.number("Pub/s"), col.number("Del/s"), col.number("Fail/s")],
            )
            if answer["types"]:
                out.table([[r["type"], r["published"], r["delivered"], r["rate"]] for r in answer["types"]],
                          [col.code("Type"), col.number("Published"), col.number("Delivered"), col.number("Per second")])
            if answer["subscribers"]:
                out.table(
                    [[r["key"], _printable(r.get("title", "")), r["delivered"], r["failed"], r["pending"], r["dead"], r["rate"]] for r in answer["subscribers"]],
                    [col.code("Subscriber"), col.text("Title"), col.number("Delivered"), col.number("Failed"), col.number("Pending"), col.number("Dead"), col.number("Per second")],
                )
            n = answer["instances"]
            out.info(f"Counting since {answer['since']} on this copy ({n} cop{'y' if n == 1 else 'ies'} in all).")
        return 0


class EventsTypesProcessor(CliCommandProcessor):
    command = "types"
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
            caller = get_cli_caller()
            items = []
            for e in self._custom.list():
                row = e.to_dict()
                if caller is not None and not has_cli_permission(caller.permissions, ADMIN):
                    spec = row.get("audience")
                    principal = CliEventPrincipal(can=lambda p: has_cli_permission(caller.permissions, p), user_id=caller.user_id)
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
            out.table([[r["type"], _audience_label(r.get("audience")), r["description"]] for r in items], [col.code("Type"), col.code("Audience"), col.text("Description")])
            return 0
        if not _holds(ADMIN):
            return _fail(out, f"forbidden: missing permission {ADMIN}")
        if action not in ("add", "update", "remove") or not type_:
            return _fail(out, "usage: events types [add|update|remove <type>]")
        caller = get_cli_caller()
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
    description = "The dead letters of a group: events its handlers failed on"
    required_permissions = [ADMIN]
    parameters = [_GROUP, *_PAGE, _JSON]

    def __init__(self, bus: Callable[[], Optional[CliEventBus]]) -> None:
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
        out.table(
            [[d.id, d.event.type, d.attempts, d.failed_at, _printable(d.error)[:100]] for d in letters],
            [col.code("Id"), col.code("Type"), col.number("Attempts"), col.text("Failed"), col.text("Error")],
            page={"skip": (page - 1) * size, "take": size}, total=total,
        )
        return 0


class EventsDeadLetterActionProcessor(CliCommandProcessor):
    required_permissions = [ADMIN]
    parameters = [
        _GROUP,
        CliCommandParameterDescriptor("id", "A dead letter id (repeat for several)", False, "string"),
        CliCommandParameterDescriptor("all", "Every dead letter of the group", False, "boolean"),
        CliCommandParameterDescriptor("yes", "Confirm (discard)", False, "boolean", ["y"]),
    ]

    def __init__(self, action: str, description: str, bus: Callable[[], Optional[CliEventBus]]) -> None:
        self._action = action
        self._description = description
        self._bus = bus

    @property
    def command(self) -> str:  # type: ignore[override]
        return self._action

    @property
    def description(self) -> str:  # type: ignore[override]
        return self._description

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int:
        bus = self._bus()
        group = _text(command, "group")
        if bus is None:
            return _fail(out, "the event bus is not available")
        if not group:
            return _fail(out, "--group is required")
        ids = _many(command, "id")
        if not ids and not _flag(command, "all"):
            return _fail(out, "one of --id and --all is required")
        if not any(g.group == group for g in (await bus.transport_stats()).groups):
            return _fail(out, f"unknown group {group}")
        if self._action == "discard" and not _flag(command, "yes"):
            return _fail(out, f"this deletes dead letters of {group}: add --yes to confirm")
        count = await (bus.replay(group, ids or None) if self._action == "replay" else bus.discard(group, ids or None))
        out.success(f"{'Replayed' if self._action == 'replay' else 'Discarded'} {count} dead letter(s) of {group}.")
        return 0


class CliEventsCommandProcessor(CliCommandProcessor):
    """The ``events`` command (see the module's docstring)."""

    command = "events"
    description = "Server events: the catalog, history, publishing, the transport and its dead letters"
    module = "events"
    icon = "📣"

    def __init__(
        self, catalog: CliEventCatalog, bus: Callable[[], Optional[CliEventBus]],
        custom: Optional[CustomEventTypes] = None, connections: Optional[Callable[[], list]] = None,
        revalidate: Optional[Callable[[], Optional[Callable[[Any], Any]]]] = None, subscribers: Any = None,
    ) -> None:
        self._list = EventsCatalogProcessor(catalog)
        processors: list[ICliCommandProcessor] = [
            self._list, EventsPublishProcessor(catalog, bus), EventsListProcessor(catalog, bus), EventsTailProcessor(catalog, bus, revalidate),
            EventsTransportProcessor(bus), EventsConnectionsProcessor(connections or (lambda: [])),
        ]
        if subscribers is not None:
            processors.append(EventsSubscribersProcessor(subscribers))
            processors.append(EventsStatsProcessor(bus, subscribers, connections or (lambda: []), lambda type_: catalog.find(type_) is not None))
        if custom is not None:
            processors.append(EventsTypesProcessor(custom))
        processors += [
            EventsDeadLettersProcessor(bus),
            EventsDeadLetterActionProcessor("replay", "Puts dead letters of a group back for delivery (--id <id>... or --all)", bus),
            EventsDeadLetterActionProcessor("discard", "Deletes dead letters of a group (--id <id>... or --all, with --yes)", bus),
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
        caller = get_cli_caller()
        if caller is not None and not has_cli_permission(caller.permissions, READ):
            out.error(f"Error: forbidden: missing permission {READ}")
            return 1
        return await self._list.handle_output(command, out)
