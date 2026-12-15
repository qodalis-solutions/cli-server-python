"""The audit log API — ``/api/v1/qcli/audit``.

``GET`` lists entries (``audit:read`` on a protected server), ``DELETE``
clears the log (``audit:clear``).  The Qodalis Console's Audit page and the
CLI's ``audit`` command read it.  Refusals answer ``{"error": "..."}``, like
the users API.
"""

from __future__ import annotations

from datetime import datetime, timezone
import time
import dataclasses
from typing import TYPE_CHECKING, Any

from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.responses import JSONResponse

from ._paging import PagingError, matches, parse_page, slice_page
from qodalis_cli_server_abstractions.audit import AuditEntry, AuditQueryOptions

if TYPE_CHECKING:
    from .cli_audit_builder import CliAuditPlugin

#: Entries returned when the request names no limit.
DEFAULT_AUDIT_LIMIT = 100
#: The most entries one request returns, so a database store never loads the
#: whole log.
MAX_AUDIT_LIMIT = 1000
#: The event recorded after the log was cleared.
AUDIT_CLEARED_EVENT = "audit_cleared"

AUDIT_READ = "audit:read"
AUDIT_CLEAR = "audit:clear"

#: Key under ``scope["state"]`` where an auth plugin stores the caller
#: (shared with ``qodalis_cli.security``; kept local so the plugin does not
#: depend on the server package).
AUTH_STATE_KEY = "qcli_auth"

BAD_PAGING = "limit and offset must be integers >= 0"


#: The fields the installed abstractions package's ``AuditQueryOptions`` has (an older one has no ``q``).
_OPTION_FIELDS = {f.name for f in dataclasses.fields(AuditQueryOptions)}


def _options(**kwargs: Any) -> AuditQueryOptions:
    """``AuditQueryOptions`` of the given fields, leaving out those an older abstractions package does not know (``q``)."""
    return AuditQueryOptions(**{k: v for k, v in kwargs.items() if k in _OPTION_FIELDS})


async def _count(store: Any, options: AuditQueryOptions, q: str | None) -> int | None:
    """The store's count, or ``None`` when it cannot count (an older store, or ``q`` that the options cannot carry)."""
    count = getattr(store, "count", None)
    if not callable(count) or (q and "q" not in _OPTION_FIELDS):
        return None
    return await count(options)


async def _stats(store: Any, options: AuditQueryOptions, edges: list[int], q: str | None) -> dict | None:
    stats = getattr(store, "stats", None)
    if not callable(stats) or (q and "q" not in _OPTION_FIELDS):
        return None
    return await stats(options, edges)


def _iso(ms: int) -> str:
    """Epoch milliseconds as an ISO 8601 UTC string (``2026-12-01T00:00:00.000Z``)."""
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.") + f"{int(ms) % 1000:03d}Z"


def _error(status: int, message: Any) -> JSONResponse:
    return JSONResponse({"error": str(message)}, status_code=status)


def _scope_caller(request: Request) -> Any:
    state = request.scope.get("state")
    if isinstance(state, dict):
        return state.get(AUTH_STATE_KEY)
    return getattr(state, AUTH_STATE_KEY, None) if state is not None else None


def _paging(request: Request, name: str) -> int | None:
    """``None`` when absent or empty; raises ``ValueError`` when not an integer >= 0."""
    raw = request.query_params.get(name)
    if raw is None or raw == "":
        return None
    value = int(raw.strip())  # ValueError for "x", "1.5", ...
    if value < 0:
        raise ValueError(name)
    return value


def _time(request: Request, name: str) -> int | None:
    """``from``/``to`` as Unix time in ms: ISO 8601 (no offset = UTC) or
    epoch milliseconds; ``None`` when absent; ``ValueError`` when neither."""
    raw = (request.query_params.get(name) or "").strip()
    if not raw:
        return None
    try:
        return int(raw)
    except ValueError:
        pass
    text = raw[:-1] + "+00:00" if raw.endswith(("Z", "z")) else raw
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        raise ValueError(f"'{name}' must be an ISO 8601 time or epoch milliseconds, got '{raw}'") from None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return int(parsed.timestamp() * 1000)


def create_audit_router(plugin: CliAuditPlugin) -> APIRouter:
    """The audit routes.  They read ``plugin.store`` on every request, so a
    store set after the router was built is used."""
    router = APIRouter(tags=["audit"])

    async def caller_of(request: Request, permission: str) -> Any:
        if plugin.authorize is not None:
            return await plugin.authorize(request, permission)
        caller = _scope_caller(request)
        # Defensive: the route policy of an auth plugin already checked it.
        can = getattr(caller, "can", None)
        if callable(can) and not can(permission):
            raise HTTPException(403, f"missing permission: {permission}")
        return caller

    async def list_entries(request: Request) -> Any:
        """Entries newest first, filtered by ``event``, ``username`` (the user
        an entry is about) and ``actor`` (who did it), all exact and
        case-insensitive, and the time range ``from`` (inclusive) / ``to``
        (exclusive; ISO 8601 or epoch milliseconds); paged with ``limit`` (default 100, at most 1000) and
        ``offset``."""
        try:
            await caller_of(request, AUDIT_READ)
        except HTTPException as exc:
            return _error(exc.status_code, exc.detail)
        try:
            limit = _paging(request, "limit")
            offset = _paging(request, "offset")
        except ValueError:
            return _error(400, BAD_PAGING)
        try:
            start = _time(request, "from")
            end = _time(request, "to")
        except ValueError as exc:
            return _error(400, exc)
        query = request.query_params
        try:
            paging = parse_page(query)
        except PagingError as exc:
            return JSONResponse(exc.body(), status_code=400)
        if paging is not None:
            # Filters (and ``q``) run before the slice, so ``total`` counts every match
            page, size = paging
            filters = dict(
                event=query.get("event") or None, username=query.get("username") or None, actor=query.get("actor") or None,
                from_=start, to=end, q=(query.get("q") or "").strip() or None,
            )
            total = await _count(plugin.store, _options(**filters), filters["q"])
            if total is not None:  # a store that counts pages with offset/limit itself
                rows = await plugin.store.get_entries(_options(**filters, limit=size, offset=(page - 1) * size or None))
                return {"items": [entry.to_dict() for entry in rows], "total": total}
            # A store that cannot count: read in chunks, filter with ``q`` here, keep only the page
            needle, first, matched, offset, chunk = filters["q"], (page - 1) * size, 0, 0, 500
            items: list[Any] = []
            while True:
                part = await plugin.store.get_entries(_options(**{**filters, "q": None}, limit=chunk, offset=offset or None))
                for e in part:
                    if needle and not matches(needle, e.event, e.username, e.actor, e.details, e.target):
                        continue
                    if first <= matched < first + size:
                        items.append(e.to_dict())
                    matched += 1
                if len(part) < chunk:
                    break
                offset += chunk
            return {"items": items, "total": matched}
        entries = await plugin.store.get_entries(AuditQueryOptions(
            event=query.get("event") or None,
            username=query.get("username") or None,
            actor=query.get("actor") or None,
            limit=DEFAULT_AUDIT_LIMIT if limit is None else min(limit, MAX_AUDIT_LIMIT),
            offset=offset or None,
            from_=start,
            to=end,
        ))
        return [entry.to_dict() for entry in entries]

    async def clear_entries(request: Request) -> Response:
        """Clears the log, then records who cleared it (``audit_cleared``)."""
        try:
            caller = await caller_of(request, AUDIT_CLEAR)
        except HTTPException as exc:
            return _error(exc.status_code, exc.detail)
        await plugin.store.clear()
        user = getattr(caller, "user", None)
        name = getattr(user, "name", None)
        user_id = getattr(user, "id", None)
        await plugin.log(AuditEntry(
            event=AUDIT_CLEARED_EVENT,
            username=name or "",
            user_id=user_id,
            details="audit log cleared",
            actor=name,
            actor_id=user_id,
            metadata={"remoteAddress": request.client.host if request.client else None},
        ))
        return Response(status_code=204)

    async def stats(request: Request) -> Any:
        """``GET /stats?from&to&buckets&event&username&actor&q`` (``audit:read``): ``{ total, buckets: [{start, end, count}],
        byEvent: [{event, count}] }`` over the whole range (``to`` defaults to now, ``from`` to 24 hours before it; ``buckets``
        1..200, default 24), counted in the store."""
        try:
            await caller_of(request, AUDIT_READ)
        except HTTPException as exc:
            return _error(exc.status_code, exc.detail)
        query = request.query_params
        try:
            start, end = _time(request, "from"), _time(request, "to")
        except ValueError as exc:
            return _error(400, exc)
        raw = query.get("buckets")
        try:
            buckets = 24 if raw in (None, "") else int(raw)
        except ValueError:
            buckets = 0
        if not 1 <= buckets <= 200:
            return JSONResponse({"error": "buckets must be a whole number from 1 to 200", "field": "buckets"}, status_code=400)
        end = int(time.time() * 1000) if end is None else end
        start = end - 24 * 3600 * 1000 if start is None else start
        if start >= end:
            return _error(400, "'from' must be before 'to'")
        width = -(-(end - start) // buckets)
        edges = [min(start + i * width, end) for i in range(buckets)] + [end]
        filters = dict(event=query.get("event") or None, username=query.get("username") or None, actor=query.get("actor") or None,
                       from_=start, to=end, q=(query.get("q") or "").strip() or None)
        result = await _stats(plugin.store, _options(**filters), edges, filters["q"])
        if result is None:  # a store that cannot count: read in chunks, filter with ``q`` here
            needle = filters["q"]
            total, counts, by_event, by_actor, offset, chunk = 0, [0] * buckets, {}, {}, 0, 500
            bucket_events: list[dict] = [{} for _ in range(buckets)]
            oldest = newest = None
            while True:
                part = await plugin.store.get_entries(_options(**{**filters, "q": None}, limit=chunk, offset=offset or None))
                for e in part:
                    if needle and not matches(needle, e.event, e.username, e.actor, e.details, e.target):
                        continue
                    total += 1
                    oldest = e.timestamp if oldest is None or e.timestamp < oldest else oldest
                    newest = e.timestamp if newest is None or e.timestamp > newest else newest
                    by_event[e.event] = by_event.get(e.event, 0) + 1
                    if e.actor:
                        by_actor[e.actor] = by_actor.get(e.actor, 0) + 1
                    for i in range(buckets):
                        if edges[i] <= e.timestamp < edges[i + 1]:
                            counts[i] += 1
                            bucket_events[i][e.event] = bucket_events[i].get(e.event, 0) + 1
                            break
                if len(part) < chunk:
                    break
                offset += chunk
            result = {"total": total, "counts": counts, "byEvent": by_event, "byActor": by_actor, "bucketEvents": bucket_events,
                      "oldest": oldest, "newest": newest}
        return {
            "total": result["total"],
            "buckets": [
                {"start": _iso(edges[i]), "end": _iso(edges[i + 1]), "count": n,
                 "byEvent": [{"event": ev, "count": c} for ev, c in sorted((result.get("bucketEvents") or [{}] * len(result["counts"]))[i].items(),
                                                                             key=lambda kv: (-kv[1], kv[0]))]}
                for i, n in enumerate(result["counts"])
            ],
            "byEvent": [{"event": ev, "count": n} for ev, n in sorted(result["byEvent"].items(), key=lambda kv: (-kv[1], kv[0]))],
            "byActor": [{"actor": a, "count": n} for a, n in sorted(result.get("byActor", {}).items(), key=lambda kv: (-kv[1], kv[0]))[:20]],
            "actors": len(result.get("byActor", {})),
            "oldest": result.get("oldest"),
            "newest": result.get("newest"),
        }

    # Declared before the list routes' "/" form so "/stats" is its own path.
    router.add_api_route("/stats", stats, methods=["GET"])
    # Both "" and "/" so neither form redirects.
    for path, in_schema in (("", True), ("/", False)):
        router.add_api_route(path, list_entries, methods=["GET"], include_in_schema=in_schema)
        router.add_api_route(
            path, clear_entries, methods=["DELETE"], status_code=204,
            response_class=Response, include_in_schema=in_schema,
        )
    return router
