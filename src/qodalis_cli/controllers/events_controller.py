"""``/api/v1/qcli/events`` (the gate requires ``events:read``; each route below checks its own permission): catalog, publish, custom types,
transport, history, connections and dead letters (contract section 9)."""

from __future__ import annotations

import re
import time
import uuid
from urllib.parse import unquote
from typing import Any, Callable, Optional

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, Response

from qodalis_cli_server_abstractions.events import (
    parse_iso_ms,
    CliEvent,
    CliEventAudience,
    CliEventPrincipal,
    CliEventPublishOptions,
    audience_allows,
    cli_event_limit_problem,
    cli_event_pattern_matches,
    limit_wire_data,
    resolve_event_delay,
    query_event_subscribers,
    validate_event_data,
)

from ..events import CliEventCatalog
from ..events.custom_types import CustomEventTypes, CustomTypeError
from ..events.stats import StatsInputError
from ..events.stats_api import StatsContext, StatsLookupError, event_stats, event_stats_history, event_subscriber_stats, event_type_stats
from ..paging import matches, parse_page_required, slice_page
from ..security import anonymous_admin_refused, auth_can, get_auth_context
from ..services.cli_event_bus import CliEventBus, CliEventGroupError, CliEventScheduleError

READ = "events:read"
PUBLISH = "events:publish"
ADMIN = "events:admin"
OPERATE = "events:operate"
_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f]")
_ABSENT: Any = object()
_TYPE = re.compile(r"^[^\s:*]+:[^\s*]+$")


def _resolve_spec(spec: Any) -> CliEventAudience:
    """A declaration's audience as the resolved form ``audience_allows`` reads (the declaration says who, the principal decides)."""
    if spec == "internal":
        return CliEventAudience(internal=True)
    if spec == "authenticated":
        return CliEventAudience(authenticated=True)
    if isinstance(spec, dict):
        if spec.get("permission"):
            return CliEventAudience(permission=spec["permission"])
        if spec.get("user"):
            # ``user: true`` is a person's own events: listed in the catalog to anyone who is signed in
            return CliEventAudience(authenticated=True)
    return CliEventAudience()


def _history_item(e: CliEvent, data: dict) -> dict[str, Any]:
    out: dict[str, Any] = {"id": e.id, "type": e.type, "timestamp": e.timestamp, "source": e.source}
    if e.correlation_id:
        out["correlationId"] = e.correlation_id
    if e.causation_id:
        out["causationId"] = e.causation_id
    out["hops"] = e.hops
    out["data"] = data
    return out


def create_events_router(
    catalog: CliEventCatalog,
    bus: Optional[CliEventBus] = None,
    custom: Optional[CustomEventTypes] = None,
    connections: Optional[Callable[[], list]] = None,
    sign_in_required: Callable[[], bool] = lambda: False,
    audit: Optional[Callable[[str, str], None]] = None,
    subscribers: Any = None,
    anonymous_admin_allowed: Optional[Callable[[], bool]] = None,
    copies: Any = None,
) -> APIRouter:
    router = APIRouter()

    def can(request: Request, permission: str) -> bool:
        return auth_can(get_auth_context(request), permission)

    def principal(request: Request) -> Optional[CliEventPrincipal]:
        ctx = get_auth_context(request)
        if ctx is None:
            return None
        user = getattr(ctx, "user", None)
        return CliEventPrincipal(can=lambda p: auth_can(ctx, p), user_id=getattr(user, "id", None))

    def refuse(permission: str) -> JSONResponse:
        return JSONResponse({"error": f"forbidden: missing permission {permission}"}, status_code=403)

    def may_operate(request: Request) -> bool:
        """``events:operate``; on a server without sign-in it is one of the permissions an anonymous caller does not have (contract 30), unless the
        host set ``allow_anonymous_admin``."""
        if get_auth_context(request) is None and anonymous_admin_allowed is not None and not anonymous_admin_allowed():
            return False
        return can(request, OPERATE)

    def refuse_operate(request: Request) -> JSONResponse:
        if get_auth_context(request) is None and anonymous_admin_allowed is not None and not anonymous_admin_allowed():
            return JSONResponse({"error": anonymous_admin_refused(OPERATE)}, status_code=403)
        return refuse(OPERATE)

    def actor_name(request: Request) -> Optional[str]:
        user = getattr(get_auth_context(request), "user", None)
        return getattr(user, "name", None) or None

    def actor(request: Request) -> str:
        user = getattr(get_auth_context(request), "user", None)
        return getattr(user, "name", None) or "anonymous"

    def note(request: Request, event: str, details: str) -> None:
        if audit:
            audit(event, f"{actor(request)}: {details}")

    def visible(request: Request, audience_spec: Any) -> bool:
        return can(request, ADMIN) or audience_allows(_resolve_spec(audience_spec), principal(request), sign_in_required())

    @router.get("/catalog")
    async def get_catalog(request: Request) -> Any:
        page, size = parse_page_required(request.query_params)
        source = request.query_params.get("source")
        items = []
        for e in catalog.search(request.query_params.get("q")):
            if source and e.source != source:
                continue
            row = e.to_dict()
            # A type whose audience the caller is not in is listed without its fields
            if not visible(request, row.get("audience")):
                row.pop("schema", None)
                row.pop("sample", None)
            items.append(row)
        return slice_page(items, page, size)

    @router.post("/publish")
    async def publish(request: Request) -> Any:
        if not can(request, PUBLISH):
            return refuse(PUBLISH)
        if bus is None:
            return JSONResponse({"error": "the event bus is not available"}, status_code=503)
        try:
            body = await request.json()
        except ValueError:
            body = {}
        body = body if isinstance(body, dict) else {}
        type_ = body.get("type")
        if not isinstance(type_, str) or not _TYPE.match(type_):
            return JSONResponse({"error": "type is namespace:name", "code": "invalid_request"}, status_code=400)
        raw = body.get("data")
        if raw is not None and not isinstance(raw, dict):
            return JSONResponse({"error": "data is an object", "code": "invalid_request"}, status_code=400)
        data = raw or {}
        declared = catalog.find(type_)
        if declared is not None and declared.publishable is not True:
            return JSONResponse({"error": f"the event type {type_} belongs to the {declared.source} plugin", "code": "reserved_event_type"}, status_code=403)
        issues = validate_event_data(declared.schema, data) if declared is not None and declared.schema else []
        if issues:
            return JSONResponse({"error": "the data does not match the event type", "code": "invalid_data", "issues": [{"field": i.field, "message": i.message} for i in issues]}, status_code=400)
        too_big = cli_event_limit_problem(type_, data)
        if too_big:
            return JSONResponse({"error": too_big, "code": "invalid_event"}, status_code=400)
        # A delay (contract 28.1): ``notBefore`` or ``delaySeconds``, not both; the event waits in the scheduled events store until it is due
        delay = resolve_event_delay(body.get("notBefore"), body.get("delaySeconds"), time.time() * 1000 if bus is None else bus._clock() * 1000)
        if not delay["ok"]:
            return JSONResponse({"error": delay["message"], "code": delay["code"]}, status_code=400)
        id_ = str(uuid.uuid4())
        try:
            if delay.get("notBefore"):
                owner = actor_name(request)
                await bus.publish_checked(
                    type_, data, None,
                    options=CliEventPublishOptions(source="manual", id=id_, not_before=delay["notBefore"], requested_by=owner),
                )
            else:
                await bus.publish(type_, data, None, options=CliEventPublishOptions(source="manual", id=id_))
        except CliEventScheduleError as err:
            return JSONResponse({"error": str(err), "code": err.code}, status_code=err.status)
        note(request, "events.publish", f"{type_} {id_}{' notBefore=' + delay['notBefore'] if delay.get('notBefore') else ''}")
        return JSONResponse({"id": id_, "type": type_, **({"notBefore": delay["notBefore"]} if delay.get("notBefore") else {})}, status_code=201)

    # The delayed events waiting for their time (contract 28.1); the data is shown only to a caller inside the event's audience, like the history
    def in_audience(request: Request, e: Any) -> bool:
        audience = CliEventAudience.from_dict(e.audience)
        return not audience.internal and audience_allows(audience, principal(request), sign_in_required())

    @router.get("/scheduled")
    async def list_scheduled(request: Request) -> Any:
        # An administrator sees every scheduled event (contract 32): no row is filtered by audience and the list is one paged query
        if not can(request, ADMIN):
            return refuse(ADMIN)
        page, size = parse_page_required(request.query_params)
        pattern = request.query_params.get("type") or None
        items, total = await bus.list_scheduled(pattern, page, size) if bus is not None else ([], 0)
        out = []
        for e in items:
            row: dict[str, Any] = {"id": e.id, "type": e.type, "source": e.source, "notBefore": e.not_before, "requestedAt": e.requested_at}
            if e.requested_by:
                row["requestedBy"] = e.requested_by
            if e.correlation_id:
                row["correlationId"] = e.correlation_id
            if e.causation_id:
                row["causationId"] = e.causation_id
            row["hops"] = e.hops
            row["data"] = e.data
            out.append(row)
        return {"total": total, "items": out}

    @router.delete("/scheduled/{id}")
    async def cancel_scheduled(id: str, request: Request) -> Any:  # noqa: A002
        if not may_operate(request):
            note(request, "events.scheduled.cancel", f"{_CONTROL.sub(' ', id)[:64]} refused forbidden")
            return refuse_operate(request)

        def gone() -> JSONResponse:
            note(request, "events.scheduled.cancel", f"{_CONTROL.sub(' ', id)[:64]} refused unknown_scheduled")
            return JSONResponse({"error": f"no scheduled event {id} (it may have gone out already)", "code": "unknown_scheduled"}, status_code=404)

        if bus is None:
            return gone()
        # Cancelling needs that the caller could see the row (contract 30)
        row = await bus.find_scheduled(id)
        if row is None:
            return gone()
        if not can(request, ADMIN) and not in_audience(request, row):
            return gone()
        if not await bus.cancel_scheduled(id):
            return gone()
        note(request, "events.scheduled.cancel", id)
        return Response(status_code=204)

    @router.get("/types")
    async def list_types(request: Request) -> Any:
        page, size = parse_page_required(request.query_params)
        items = []
        for e in (custom.list() if custom else []):
            if not matches(request.query_params.get("q"), e.type, e.description):
                continue
            row = e.to_dict()
            if not visible(request, row.get("audience")):
                row.pop("schema", None)
                row.pop("sample", None)
            items.append(row)
        return slice_page(items, page, size)

    def failure(err: CustomTypeError) -> JSONResponse:
        body: dict[str, Any] = {"error": str(err), "code": err.code}
        if err.issues:
            body["issues"] = err.issues
        return JSONResponse(body, status_code=err.status)

    async def body_of(request: Request) -> Any:
        try:
            return await request.json()
        except ValueError:
            return {}

    @router.post("/types")
    async def create_type(request: Request) -> Any:
        if not can(request, ADMIN):
            return refuse(ADMIN)
        if custom is None:
            return JSONResponse({"error": "custom types are not available"}, status_code=503)
        try:
            created = await custom.create(await body_of(request), actor(request))
        except CustomTypeError as err:
            return failure(err)
        return JSONResponse(created.to_dict(), status_code=201)

    @router.put("/types/{type}")
    async def update_type(type: str, request: Request) -> Any:  # noqa: A002
        if not can(request, ADMIN):
            return refuse(ADMIN)
        if custom is None:
            return JSONResponse({"error": "custom types are not available"}, status_code=503)
        try:
            return (await custom.update(type, await body_of(request), actor(request))).to_dict()
        except CustomTypeError as err:
            return failure(err)

    @router.delete("/types/{type}")
    async def delete_type(type: str, request: Request) -> Any:  # noqa: A002
        if not can(request, ADMIN):
            return refuse(ADMIN)
        if custom is None:
            return JSONResponse({"error": "custom types are not available"}, status_code=503)
        try:
            await custom.remove(type, actor(request))
        except CustomTypeError as err:
            return failure(err)
        return Response(status_code=204)

    @router.get("/transport")
    async def transport() -> Any:
        if bus is None:
            return {"name": "memory", "durable": False, "groups": []}
        stats = await bus.transport_stats()
        return {"name": stats.name, "durable": stats.durable, "instanceId": bus.instance_id, **({"instances": stats.instances} if stats.instances is not None else {}), "groups": [g.to_dict() for g in stats.groups]}

    @router.get("/history")
    async def history(request: Request) -> Any:
        page, size = parse_page_required(request.query_params)
        admin = can(request, ADMIN)
        # What one subscriber received (contract 27.2): only a transport that records its deliveries can say; the others answer ``recorded: false``
        subscriber = request.query_params.get("subscriber") or None
        if subscriber is not None:
            if not admin:
                return refuse(ADMIN)
            entries, _incomplete = await subscribers.collect() if subscribers is not None else ([], False)
            found = query_event_subscribers(entries, {"page": 1, "size": 10**9}, lambda permission: can(request, permission))["items"]
            item = next((i for i in found if i.get("key") == subscriber), None)
            if item is None:
                return JSONResponse({"error": f"no subscriber {subscriber}", "code": "unknown_subscriber"}, status_code=404)
            delivered = await bus.delivered_to(item["group"], page, size) if bus is not None and item.get("group") else None
            if delivered is None:
                return {"items": [], "total": 0, "recorded": False}
            return {"items": [_history_item(e, e.data) for e in delivered[0]], "total": delivered[1], "recorded": True}
        who = principal(request)
        type_ = request.query_params.get("type") or None
        correlation = request.query_params.get("correlationId")
        items = []
        for e in reversed(bus.history() if bus else []):
            if type_ and not cli_event_pattern_matches(e.type, type_):
                continue
            if correlation and e.correlation_id != correlation:
                continue
            if not matches(request.query_params.get("q"), e.type, e.source):
                continue
            if not admin and (e.audience.internal or not audience_allows(e.audience, who, sign_in_required())):
                continue
            entry = catalog.find(e.type)
            items.append(_history_item(e, e.data if admin else limit_wire_data(entry.schema if entry else None, e.data)))
        return slice_page(items, page, size)

    @router.get("/connections")
    async def list_connections(request: Request) -> Any:
        if not can(request, ADMIN):
            return refuse(ADMIN)
        page, size = parse_page_required(request.query_params)
        rows = sorted(connections() if connections else [], key=lambda c: c["connectedAt"], reverse=True)
        return slice_page(rows, page, size)

    def stats_context(request: Request) -> StatsContext:
        return StatsContext(
            bus, subscribers, lambda permission: can(request, permission), lambda: len(connections() if connections else []),
            lambda type_: catalog.find(type_) is not None, copies=copies,
        )

    async def stats_route(request: Request, answer: Callable[[], Any]) -> Any:
        if not can(request, ADMIN):
            return refuse(ADMIN)
        if bus is None:
            return {"enabled": False}
        try:
            result = answer()
            return await result if hasattr(result, "__await__") else result
        except StatsInputError as err:
            return JSONResponse({"error": str(err), "field": err.field, "code": "invalid_request"}, status_code=400)
        except StatsLookupError as err:
            return JSONResponse({"error": str(err), "code": err.code}, status_code=err.status)

    # Numbers per type and per subscriber (contract 27.2)
    @router.get("/stats")
    async def get_stats(request: Request) -> Any:
        return await stats_route(request, lambda: event_stats(stats_context(request), request.query_params))

    @router.get("/stats/history")
    async def get_stats_history(request: Request) -> Any:
        return await stats_route(request, lambda: event_stats_history(stats_context(request), request.query_params))

    @router.get("/types/{type}/stats")
    async def get_type_stats(type: str, request: Request) -> Any:  # noqa: A002
        return await stats_route(request, lambda: event_type_stats(stats_context(request), type))

    @router.get("/subscribers/{key}/stats")
    async def get_subscriber_stats(key: str, request: Request) -> Any:
        # A key is already URL-safe (``user%3A%2A``): the raw segment is the key; a client that encoded it once more is understood too
        raw_path = (request.scope.get("raw_path") or b"").decode("latin-1").split("?")[0]
        found = re.search(r"/subscribers/([^/]+)/stats$", raw_path)
        raw = found.group(1) if found else key

        async def answer() -> Any:
            try:
                return await event_subscriber_stats(stats_context(request), raw)
            except StatsLookupError as err:
                decoded = unquote(raw)
                if err.status == 404 and decoded != raw:
                    return await event_subscriber_stats(stats_context(request), decoded)
                raise

        return await stats_route(request, answer)

    @router.get("/subscribers")
    async def list_subscribers(request: Request) -> Any:
        """Who reacts to events (contract 26.2): flows, runs waiting for an event, jobs, handlers and sockets.  ``size`` is up to 500 here."""
        if not can(request, ADMIN):
            return refuse(ADMIN)

        def whole(name: str, fallback: int, high: int) -> Any:
            raw = request.query_params.get(name)
            if raw is None or raw == "":
                return fallback
            number = int(raw) if re.fullmatch(r"\d+", raw) else 0
            if number < 1 or number > high:
                return JSONResponse({"error": f"{name} must be a whole number from 1 to {high}", "field": name}, status_code=400)
            return number

        page = whole("page", 1, 1_000_000)
        if isinstance(page, JSONResponse):
            return page
        size = whole("size", 20, 500)
        if isinstance(size, JSONResponse):
            return size
        entries, incomplete = await subscribers.collect() if subscribers is not None else ([], False)
        query = {"type": request.query_params.get("type") or None, "kind": request.query_params.get("kind") or None,
                 "q": request.query_params.get("q") or None, "page": page, "size": size}
        answer = query_event_subscribers(entries, query, lambda permission: can(request, permission))
        return {**answer, **({"incomplete": True} if incomplete else {})}

    # The groups, which are the queues (contract 28.3)
    @router.get("/groups")
    async def list_groups(request: Request) -> Any:
        if not can(request, ADMIN):
            return refuse(ADMIN)
        page, size = parse_page_required(request.query_params)
        every = await bus.list_groups() if bus is not None else []
        items = sorted((g for g in every if matches(request.query_params.get("q"), g["group"], g["pattern"], g.get("title", ""), g["source"])), key=lambda g: g["group"])
        return slice_page(items, page, size)

    # Operating a group (contract 28.2): ``events:operate``, audited with who, group and count (or old and new state); a system group needs ``confirm=<group>``
    async def operate(request: Request, group: str, event: str, action: Callable[[Optional[str]], Any]) -> Any:
        shown = _CONTROL.sub(" ", group)[:200]
        if not may_operate(request):
            note(request, event, f"{shown} refused forbidden")
            return refuse_operate(request)
        if bus is None:
            return JSONResponse({"error": "the event bus is not available"}, status_code=503)
        raw = request.query_params.get("confirm")
        if raw is None:
            body = await body_of(request)
            raw = body.get("confirm") if isinstance(body, dict) else None
        confirm = raw if isinstance(raw, str) else None
        try:
            body, audit_text = await action(confirm)
            note(request, event, f"{shown} {audit_text}")
            return body
        except CliEventGroupError as err:
            # Every attempt leaves an entry (contract 30): refused with the code, or failed with the message
            note(request, event, f"{shown} refused {err.code}")
            return JSONResponse({"error": str(err), "code": err.code}, status_code=err.status)
        except Exception as err:  # noqa: BLE001
            note(request, event, f"{shown} failed {_CONTROL.sub(' ', str(err))[:200]}")
            return JSONResponse({"error": f"{group}: the action failed", "code": "action_failed"}, status_code=500)

    def state_route(path: str, state: str) -> None:
        @router.post(f"/groups/{{group}}/{path}")
        async def change_state(group: str, request: Request) -> Any:
            async def action(confirm: Optional[str]) -> tuple:
                info = await bus.require_group(group)
                done = await bus.set_group_state(group, state, confirm)
                body: dict[str, Any] = {"group": group, "state": done["state"], "previous": done["previous"], "durable": done["durable"]}
                if info.get("pauseEffect"):
                    body["pauseEffect"] = info["pauseEffect"]
                return body, f"{done['previous']} -> {done['state']}"

            return await operate(request, group, f"events.group.{path}", action)

    state_route("pause", "paused")
    state_route("resume", "running")

    @router.post("/groups/{group}/purge")
    async def purge_group(group: str, request: Request) -> Any:
        async def action(confirm: Optional[str]) -> tuple:
            done = await bus.purge_group(group, confirm)
            return {"group": group, "purged": done["purged"]}, str(done["purged"])

        return await operate(request, group, "events.group.purge", action)

    def before_of(asked: Any) -> Optional[str]:
        """``before``: absent is ``None``; present it must be a time that can be read, as the answer of the earlier run gave it (contract 34)."""
        if asked is _ABSENT:
            return None
        if not isinstance(asked, str) or len(asked) > 40 or parse_iso_ms(asked) is None:
            raise CliEventGroupError(400, "invalid_request", "before is the time a run began, as the answer of the earlier run gave it")
        return asked

    def dead_letter_run(name: str) -> None:
        @router.post(f"/groups/{{group}}/dead-letters/{name}-all")
        async def run_all(group: str, request: Request) -> Any:
            async def action(confirm: Optional[str]) -> tuple:
                asked = request.query_params.get("before")
                if asked is None:
                    body = await body_of(request)
                    asked = body.get("before", _ABSENT) if isinstance(body, dict) else _ABSENT
                done = await bus.act_on_all_dead_letters(group, name, confirm, before_of(asked))
                return {"group": group, "count": done["count"], "more": done["more"], "before": done["before"]}, f"{done['count']}{'+' if done['more'] else ''}"

            return await operate(request, group, f"events.group.{name}-all", action)

    dead_letter_run("replay")
    dead_letter_run("discard")

    async def known_group(group: str) -> bool:
        if bus is None:
            return False
        return any(g.group == group for g in (await bus.transport_stats()).groups)

    @router.get("/dead-letters")
    async def dead_letters(request: Request) -> Any:
        if not can(request, ADMIN):
            return refuse(ADMIN)
        page, size = parse_page_required(request.query_params)
        group = request.query_params.get("group") or ""
        if not group:
            return JSONResponse({"error": "group is required", "code": "group_required"}, status_code=400)
        if not await known_group(group):
            return JSONResponse({"error": f"unknown group {group}", "code": "unknown_group"}, status_code=404)
        letters, total = await bus.dead_letters(group, page, size)  # type: ignore[union-attr]
        return {"items": [d.to_dict() for d in letters], "total": total}

    async def dead_letter_action(request: Request, action: str) -> Any:
        """By ids (or all of a group without ids): ``events:operate`` like the group routes, a system group needs ``confirm``, at most 500 ids a call, audited."""
        body = await body_of(request)
        body = body if isinstance(body, dict) else {}
        group, ids = body.get("group"), body.get("ids")
        if not may_operate(request):
            note(request, f"events.{action}", f"{_CONTROL.sub(' ', group)[:200] if isinstance(group, str) else ''} refused forbidden".strip())
            return refuse_operate(request)
        if not isinstance(group, str) or not group:
            return JSONResponse({"error": "group is required", "code": "group_required"}, status_code=400)
        key = "replayed" if action == "replay" else "discarded"

        async def run(confirm: Optional[str]) -> tuple:
            # Checked inside the audited action, after the permission (contract 34): ``ids`` absent is the whole group, present a non-empty list of strings
            if "ids" in body and not (isinstance(ids, list) and 0 < len(ids) and all(isinstance(i, str) for i in ids)):
                raise CliEventGroupError(400, "invalid_request", "ids is a non-empty list of ids; leave it out for the whole group")
            if "ids" not in body:  # no ids: the group's replay all / discard all
                done = await bus.act_on_all_dead_letters(group, action, confirm, before_of(body.get("before", _ABSENT)))
                return {key: done["count"], "more": done["more"], "before": done["before"]}, f"{done['count']}{'+' if done['more'] else ''}"
            count = await bus.act_on_dead_letters(group, action, ids, confirm)
            return {key: count}, str(count)

        return await operate(request, group, f"events.{action}", run)

    @router.post("/dead-letters/replay")
    async def replay(request: Request) -> Any:
        return await dead_letter_action(request, "replay")

    @router.post("/dead-letters/discard")
    async def discard(request: Request) -> Any:
        return await dead_letter_action(request, "discard")

    return router
