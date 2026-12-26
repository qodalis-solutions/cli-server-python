"""The answers of ``GET /events/stats``, ``/stats/history``, ``/types/<type>/stats`` and ``/subscribers/<key>/stats`` (contract 27.2), shared by the
routes and the ``events stats`` command.  Shapes and rounding are the Node server's."""

from __future__ import annotations

import re
from typing import Any, Callable, Mapping, Optional

from qodalis_cli_server_abstractions.events import event_subscriber_key, query_event_subscribers

from .copies import MAX_SAFE, sum_events
from .stats import MAX_UNDECLARED_TYPES, OTHER_UNDECLARED_TYPE, history_window, iso, rate_of, stats_answer


class StatsLookupError(Exception):
    """An error the caller turns into a status and a code."""

    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.code = code


class StatsContext:
    def __init__(self, bus: Any, subscribers: Any, can: Callable[[str], bool], connections: Callable[[], int], declared: Callable[[str], bool],
                 now: Optional[Callable[[], float]] = None, copies: Any = None) -> None:
        self.bus = bus
        self.subscribers = subscribers
        self.can = can
        self.connections = connections
        #: Whether a type is declared (a declared type that was never published answers zeros).
        self.declared = declared
        self.now = now
        #: The copies service (contract 29.1): the numbers are summed over the copies, or read for one with ``copy``.
        self.copies = copies


def point_json(p: list) -> dict:
    return {"t": p[0], "published": p[1], "delivered": p[2], "failed": p[3], "pending": p[4], "inFlight": p[5], "dead": p[6]}


async def _visible_items(ctx: StatsContext) -> dict:
    entries, _incomplete = await ctx.subscribers.collect() if ctx.subscribers is not None else ([], False)
    items = query_event_subscribers(entries, {"page": 1, "size": 10**9}, ctx.can)["items"]
    found: dict[str, dict] = {}
    for item in items:
        key = item.get("key")
        if key is not None and key not in found:
            found[key] = item
    return found


async def _gauges_of(bus: Any) -> tuple:
    gauges: dict[str, dict] = {}
    group_keys: dict[str, dict] = {}
    instances = 1
    try:
        t = await bus.transport_stats()
        instances = t.instances if t.instances is not None else 1
        for g in t.groups:
            key = event_subscriber_key({"kind": "handler", "pattern": g.pattern, "source": g.source, "group": g.group})
            gauges[key] = {"pending": g.pending, "inFlight": g.in_flight, "dead": g.dead}
            group_keys[g.group] = {"key": key, "pattern": g.pattern, "source": g.source}
    except Exception:  # noqa: BLE001 - the transport does not answer: no backlog numbers
        pass
    return gauges, instances, group_keys


def _subscriber_row(c: Any, gauges: Mapping[str, Mapping[str, int]], item: Optional[Mapping[str, Any]]) -> Optional[dict]:
    # The counter of a flow or job is shown only to a caller who may see that flow or job (its key holds the id)
    if c.meta["kind"] in ("flow", "job") and item is None:
        return None
    g = gauges.get(c.key)
    row: dict[str, Any] = {"key": c.key, "kind": c.meta["kind"], "source": c.meta["source"]}
    if c.meta.get("group"):
        row["group"] = c.meta["group"]
    if item is not None and item.get("id") is not None:
        row["id"] = item["id"]
    if item is not None and item.get("title"):
        row["title"] = item["title"]
    row.update({
        "delivered": c.delivered, "failed": c.failed, "retried": c.retried, "deadLettered": c.dead_lettered,
        "pending": g["pending"] if g else 0, "inFlight": g["inFlight"] if g else 0, "dead": g["dead"] if g else 0, "rate": rate_of(c.ring),
    })
    if c.last_delivered_at:
        row["lastDeliveredAt"] = iso(c.last_delivered_at)
    if c.last_failed_at:
        row["lastFailedAt"] = iso(c.last_failed_at)
    if c.last_error is not None:
        row["lastError"] = c.last_error
    return row


def _zero_row(key: str, item: Optional[Mapping[str, Any]], g: Optional[Mapping[str, int]] = None) -> dict:
    row: dict[str, Any] = {"key": key, "kind": item["kind"] if item else "handler", "source": item["source"] if item else "core"}
    if item is not None and item.get("group"):
        row["group"] = item["group"]
    if item is not None and item.get("id") is not None:
        row["id"] = item["id"]
    if item is not None and item.get("title"):
        row["title"] = item["title"]
    row.update({
        "delivered": 0, "failed": 0, "retried": 0, "deadLettered": 0,
        "pending": g["pending"] if g else 0, "inFlight": g["inFlight"] if g else 0, "dead": g["dead"] if g else 0, "rate": 0,
    })
    return row


async def _all_subscriber_rows(ctx: StatsContext) -> tuple:
    """Every subscriber row: the counters, plus the groups of the transport that have a backlog and no counter yet."""
    stats = ctx.bus.stats
    (gauges, instances, group_keys), items = await _gauges_of(ctx.bus), await _visible_items(ctx)
    rows: list = []
    seen: set = set()
    for c in stats.all_subscribers():
        seen.add(c.key)
        row = _subscriber_row(c, gauges, items.get(c.key))
        if row is not None:
            rows.append(row)
    for key, g in gauges.items():
        if key in seen or not (g["pending"] or g["inFlight"] or g["dead"]):
            continue
        rows.append(_zero_row(key, items.get(key), g))
    return rows, instances, gauges, group_keys


def _limit_of(raw: Any, name: str, fallback: int, high: int) -> int:
    if raw is None or raw == "":
        return fallback
    n = raw if isinstance(raw, int) and not isinstance(raw, bool) else (int(raw) if isinstance(raw, str) and raw.isascii() and raw.isdigit() else None)
    if n is None or n < 1 or n > high:
        raise StatsLookupError(400, "invalid_request", f"{name} must be a whole number from 1 to {high}")
    return n


def _now_seconds(ctx: StatsContext) -> int:
    return int((ctx.now or ctx.bus.stats.clock)())


def _flag_of(value: Any, name: str) -> bool:
    """A true/false query value: absent is true; ``0``/``false`` is false, ``1``/``true`` is true, anything else is a 400."""
    if value is None:
        return True
    if value in ("0", "false"):
        return False
    if value in ("1", "true"):
        return True
    raise StatsLookupError(400, "invalid_request", f"{name} must be 0, 1, true or false")


def add_peer_types(type_rows: list, peer_types: Mapping[str, int], declared: Callable[[str], bool]) -> None:
    """The types of the other copies added to the rows in one pass (a dict by type).  A peer's undeclared names obey the budget of this copy's own: 200
    names, the rest go to ``(other undeclared)``, so a heartbeat cannot push real types out of the numbers or make the answer large (contract 32)."""
    by_type = {row["type"]: row for row in type_rows}
    undeclared = sum(1 for row in type_rows if row["type"] != OTHER_UNDECLARED_TYPE and not declared(row["type"]))
    for type_, published in peer_types.items():
        row = by_type.get(type_)
        if row is None:
            name = type_
            if not declared(type_):
                if undeclared < MAX_UNDECLARED_TYPES:
                    undeclared += 1
                else:
                    name = OTHER_UNDECLARED_TYPE
            row = by_type.get(name)
            if row is None:
                row = by_type[name] = {"type": name, "published": 0, "delivered": 0, "rate": 0}
                type_rows.append(row)
        row["published"] = min(row["published"] + published, MAX_SAFE)


def _add_copies(others: list, rows: list, type_rows: list, group_keys: Mapping[str, Mapping[str, str]], items: Mapping[str, Any], declared: Callable[[str], bool]) -> dict:
    """What the other copies did, added to this copy's rows and totals (contract 29.1)."""
    total = sum_events(others)
    by_key = {r["key"]: r for r in rows}
    by_group: dict[str, dict] = {}
    for r in rows:
        if r.get("group") and r["kind"] == "handler":
            by_group.setdefault(r["group"], r)
    for g in total["groups"].values():
        at = group_keys.get(g["group"])
        row = by_key.get(at["key"]) if at else by_group.get(g["group"])
        if row is not None:
            row["delivered"] = min(row["delivered"] + g["delivered"], MAX_SAFE)
            row["failed"] = min(row["failed"] + g["failed"], MAX_SAFE)
            row["retried"] = min(row["retried"] + g["retried"], MAX_SAFE)
            row["deadLettered"] = min(row["deadLettered"] + g["dead"], MAX_SAFE)
        elif at is not None:
            item = items.get(at["key"])
            rows.append({
                "key": at["key"], "kind": "handler", "source": at["source"], "group": g["group"], **({"title": item["title"]} if item and item.get("title") else {}),
                "delivered": g["delivered"], "failed": g["failed"], "retried": g["retried"], "deadLettered": g["dead"], "pending": 0, "inFlight": 0, "dead": 0, "rate": 0,
            })
    add_peer_types(type_rows, total["types"], declared)
    return {"published": total["published"], "delivered": total["delivered"], "failed": total["failed"]}


async def event_stats(ctx: StatsContext, query: Mapping[str, Any]) -> dict:
    """``GET /events/stats`` (and the command's overview): the numbers of every copy added together; ``copy`` asks for one copy's."""
    stats = ctx.bus.stats
    if stats is None:
        return {"enabled": False}
    n_types = _limit_of(query.get("types"), "types", 10, 100)
    n_subs = _limit_of(query.get("subscribers"), "subscribers", 10, 100)
    # ``?internal=0|false`` leaves the declared internal types out of ``types`` (the totals still count them)
    if hasattr(query, "getlist") and len(query.getlist("internal")) > 1:
        raise StatsLookupError(400, "invalid_request", "internal must be 0, 1, true or false")
    include_internal = _flag_of(query.get("internal"), "internal")
    raw_copy = query.get("copy")
    copy = raw_copy if isinstance(raw_copy, str) and raw_copy else None
    if raw_copy is not None and not copy:
        raise StatsLookupError(400, "invalid_request", "copy must be the instance id of a copy")
    other = ctx.copies.heartbeat_of(copy) if copy and copy != ctx.bus.instance_id and ctx.copies is not None else None
    if copy and copy != ctx.bus.instance_id and other is None:
        raise StatsLookupError(404, "unknown_copy", f"no copy {copy[:100]} sent a heartbeat in the last 2 minutes")
    rows, instances, gauges, group_keys = await _all_subscriber_rows(ctx)
    items = await _visible_items(ctx)
    type_rows = [stats.type_row(c) for c in stats.all_types()]
    t = stats.totals()
    own = {"published": t["published"], "delivered": t["delivered"], "failed": t["failed"]}
    added = {"published": 0, "delivered": 0, "failed": 0}
    rows_out, types_out = rows, type_rows
    if other is not None:
        # One other copy: its heartbeat is all that is known, the backlog is the transport's and is shared
        rows_out, types_out = [], []
        own = {"published": 0, "delivered": 0, "failed": 0}
        added = _add_copies([other], rows_out, types_out, group_keys, items, ctx.declared)
        for r in rows_out:
            g = gauges.get(r["key"])
            if g is not None:
                r.update({"pending": g["pending"], "inFlight": g["inFlight"], "dead": g["dead"]})
    elif copy is None and ctx.copies is not None:
        added = _add_copies(ctx.copies.heartbeats()[1:], rows_out, types_out, group_keys, items, ctx.declared)
    total_gauges = {"pending": 0, "inFlight": 0, "dead": 0}
    for g in gauges.values():
        for name in total_gauges:
            total_gauges[name] += g[name]
    for row in types_out:
        if stats.internal is not None and stats.internal(row["type"]):
            row["internal"] = True
    answer = stats_answer(types_out, rows_out, {"types": n_types, "subscribers": n_subs, "includeInternal": include_internal})
    # The delayed events waiting for their time (contract 28.1): per type, and in all
    scheduled = await _scheduled_counts(ctx.bus)
    return {
        "enabled": True, "instanceId": other["instanceId"] if other is not None else ctx.bus.instance_id, "instances": instances,
        **({"copies": 1 if copy else len(ctx.copies.heartbeats())} if ctx.copies is not None else {}), "since": iso(stats.since),
        "totals": {
            "published": min(own["published"] + added["published"], MAX_SAFE), "delivered": min(own["delivered"] + added["delivered"], MAX_SAFE),
            "failed": min(own["failed"] + added["failed"], MAX_SAFE),
            **total_gauges, "socketsSent": 0 if other is not None else stats.sockets_sent, "socketsDropped": 0 if other is not None else stats.sockets_dropped,
            "connections": 0 if other is not None else ctx.connections(),
            "rates": {"published": 0, "delivered": 0, "failed": 0} if other is not None else t["rates"], "scheduled": sum(scheduled.values()),
        },
        "types": [{**row, "scheduled": scheduled.get(row["type"], 0)} for row in answer["types"]], "subscribers": answer["subscribers"],
    }


async def _scheduled_counts(bus: Any) -> dict:
    counts = getattr(bus, "scheduled_counts", None)
    if counts is None:
        return {}
    try:
        return await counts()
    except Exception:  # noqa: BLE001 - the store does not answer: no scheduled numbers
        return {}


async def event_stats_history(ctx: StatsContext, query: Mapping[str, Any]) -> dict:
    """``GET /events/stats/history``."""
    stats = ctx.bus.stats
    if stats is None:
        return {"enabled": False}
    type_ = query.get("type") if isinstance(query.get("type"), str) and query.get("type") else None
    subscriber = query.get("subscriber") if isinstance(query.get("subscriber"), str) and query.get("subscriber") else None
    if type_ and subscriber:
        raise StatsLookupError(400, "invalid_request", "ask for a type or a subscriber, not both")
    # A flow's or job's numbers are for a caller who may read it: for anyone else its key answers as one that does not exist (contract 30)
    if subscriber and re.match(r"^(flow|job|flow-wait)~", subscriber) and subscriber not in await _visible_items(ctx):
        raise StatsLookupError(404, "unknown_subscriber", f"no subscriber {subscriber}")
    kind = "type" if type_ else "subscriber" if subscriber else "total"
    window = history_window(query, _now_seconds(ctx))
    points = stats.history(kind, type_ or subscriber, window)
    if points is None:
        raise StatsLookupError(404, "no_history", f"{'the type ' + type_ if type_ else 'the subscriber ' + str(subscriber)} was never among the busiest, so it has no history")
    return {"enabled": True, "step": window["step"], "points": [point_json(p) for p in points]}


def _last_hour(ctx: StatsContext, kind: str, name: str) -> list:
    now = _now_seconds(ctx)
    points = ctx.bus.stats.history(kind, name, {"from": now - 3600, "to": now, "step": 10})
    return [point_json(p) for p in points or []]


async def event_type_stats(ctx: StatsContext, type_: str) -> dict:
    """``GET /events/types/<type>/stats``."""
    stats = ctx.bus.stats
    if stats is None:
        return {"enabled": False}
    c = stats.type_counter(type_)
    if c is None and not ctx.declared(type_):
        raise StatsLookupError(404, "unknown_type", f"no event type {type_} was published or declared")
    row = stats.type_row(c) if c is not None else {"type": type_, "published": 0, "delivered": 0, "rate": 0}
    if stats.internal is not None and stats.internal(type_):
        row["internal"] = True
    scheduled = (await _scheduled_counts(ctx.bus)).get(type_, 0)
    return {"enabled": True, **row, "scheduled": scheduled, "step": 10, "points": _last_hour(ctx, "type", type_)}


async def event_subscriber_stats(ctx: StatsContext, key: str) -> dict:
    """``GET /events/subscribers/<key>/stats``: the key as the list gives it."""
    stats = ctx.bus.stats
    if stats is None:
        return {"enabled": False}
    rows, _instances, _gauges, _keys = await _all_subscriber_rows(ctx)
    row = next((r for r in rows if r["key"] == key), None)
    if row is None:
        # A subscriber that exists but was never counted (nothing delivered yet) answers zeros
        item = (await _visible_items(ctx)).get(key)
        if item is None:
            raise StatsLookupError(404, "unknown_subscriber", f"no subscriber {key}")
        row = _zero_row(key, item)
    return {"enabled": True, **row, "step": 10, "points": _last_hour(ctx, "subscriber", key)}
