"""The numbers the bus keeps (contract 27.1): counters per event type and per subscriber key, totals, a sampler's history.  The pure parts (history
folding, rates, ordering, the history window) take plain values and no clock, so ``fixtures/2026-12-26-event-stats-vectors.json`` drives them for every
port.  Counting is a dict lookup and integer increments; nothing else happens on the publish and delivery paths."""

from __future__ import annotations

import asyncio
import logging
import math
import re
import time
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable, Iterable, Mapping, Optional

logger = logging.getLogger(__name__)

#: Interval of the sampler, seconds.
STATS_INTERVAL_SECONDS = 10
#: Points at full resolution are kept for this long; older ones are folded into buckets.
FULL_RESOLUTION_SECONDS = 3600
BUCKET_SECONDS = 300
HISTORY_SECONDS = 24 * 3600
MAX_COUNTED_TYPES = 2000
#: The types that are not declared (anyone with ``events:publish`` can invent them) share this many counters; the rest are counted together (contract 30).
MAX_UNDECLARED_TYPES = 200
OTHER_UNDECLARED_TYPE = "(other undeclared)"
MAX_COUNTED_SUBSCRIBERS = 2000
#: Per interval, this many of the busiest types and subscriber keys get a point in their own series.
BUSIEST_PER_INTERVAL = 50
#: Series kept per kind (types, subscribers); the one that had no point for the longest leaves.
MAX_SERIES = 200
MAX_ERROR_CHARS = 300
#: Intervals the rates look at: the last minute.
RATE_INTERVALS = 6

#: ``[t, published, delivered, failed, pending, in_flight, dead]``: ``t`` in whole epoch seconds, the first three are counts since the previous
#: point, the rest gauges.
StatsPoint = list


def _number(value: float) -> Any:
    """A whole number as an ``int`` (``2``, not ``2.0``), like JSON from the Node server."""
    return int(value) if float(value).is_integer() else value


def _round3(value: float) -> Any:
    """Rounded to three decimals the way JavaScript's ``Math.round`` does (halves go up)."""
    return _number(math.floor(value * 1000 + 0.5) / 1000)


def iso(seconds: float) -> str:
    """``2026-12-26T01:17:10.431Z``: what ``Date#toISOString`` writes."""
    return datetime.fromtimestamp(seconds, timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def fold_points(start: int, points: list) -> list:
    """Folds the points of one bucket into one at ``start``: counts add up, gauges are the newest point's."""
    published = delivered = failed = 0
    newest = points[0]
    for p in points:
        published += p[1]
        delivered += p[2]
        failed += p[3]
        if p[0] >= newest[0]:
            newest = p
    return [start, published, delivered, failed, newest[4], newest[5], newest[6]]


def rate_of(deltas: Iterable[float], interval_seconds: float = STATS_INTERVAL_SECONDS) -> Any:
    """The per-second rate over the last minute from the latest per-interval counts (oldest first); fewer intervals than a minute divide by the time
    they cover."""
    used = list(deltas)[-RATE_INTERVALS:]
    if not used:
        return 0
    return _round3(sum(used) / (len(used) * interval_seconds))


class StatsSeries:
    """The points of one series: full resolution for the last hour, 5-minute buckets up to 24 hours."""

    def __init__(self) -> None:
        #: ``(point, raw)``: ``raw`` is False once the point is the result of a fold (never folded again).
        self._points: list = []
        self.last_t = 0

    def add(self, p: list) -> None:
        self._points.append((p, True))
        self.last_t = p[0]

    def __len__(self) -> int:
        return len(self._points)

    def compact(self, now: int) -> None:
        """Folds the whole buckets that ended more than an hour before ``now``, once, and drops what is older than 24 hours."""
        limit = now - FULL_RESOLUTION_SECONDS
        oldest = now - HISTORY_SECONDS
        out: list = []
        group: list = []
        group_start = 0

        def flush() -> None:
            nonlocal group
            if group:
                out.append((fold_points(group_start, group), False))
            group = []

        for p, raw in self._points:
            if p[0] < oldest:
                continue
            start = (p[0] // BUCKET_SECONDS) * BUCKET_SECONDS
            if raw and start + BUCKET_SECONDS <= limit:
                if group and start != group_start:
                    flush()
                group_start = start
                group.append(p)
            else:
                flush()
                out.append((p, raw))
        flush()
        self._points = out

    def range(self, from_: int, to: int, step: int) -> list:
        """The points from ``from_`` to ``to`` (inclusive) folded into buckets of ``step`` seconds."""
        buckets: dict[int, list] = {}
        for p, _raw in self._points:
            if p[0] < from_ or p[0] > to:
                continue
            buckets.setdefault((p[0] // step) * step, []).append(p)
        return [fold_points(start, buckets[start]) for start in sorted(buckets)]


class StatsInputError(Exception):
    """A history query that cannot be answered (400): ``field`` names the parameter."""

    status = 400

    def __init__(self, message: str, field: str) -> None:
        super().__init__(message)
        self.field = field


_WHOLE = re.compile(r"^-?[0-9]+$")


def _whole(value: Any, name: str) -> Optional[int]:
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        raise StatsInputError(f"{name} must be a whole number of seconds", name)
    if isinstance(value, str):
        if not _WHOLE.fullmatch(value):
            raise StatsInputError(f"{name} must be a whole number of seconds", name)
        return int(value)
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    raise StatsInputError(f"{name} must be a whole number of seconds", name)


def history_window(query: Mapping[str, Any], now: int) -> dict:
    """The window and step of a history query (``from``, ``to``, ``step``, whole epoch seconds): the default is the last hour at 10 seconds; a window
    that starts earlier is 300."""
    to = _whole(query.get("to"), "to")
    to = now if to is None else to
    given = _whole(query.get("from"), "from")
    from_ = max(to - FULL_RESOLUTION_SECONDS if given is None else given, now - HISTORY_SECONDS)
    if from_ >= to:
        raise StatsInputError("from must be before to", "from")
    explicit = _whole(query.get("step"), "step")
    if explicit is not None and (explicit < STATS_INTERVAL_SECONDS or explicit > 86400):
        raise StatsInputError("step must be a whole number of seconds from 10 to 86400", "step")
    step = explicit if explicit is not None else (STATS_INTERVAL_SECONDS if from_ >= now - FULL_RESOLUTION_SECONDS else BUCKET_SECONDS)
    return {"from": from_, "to": to, "step": step}


def order_types(rows: Iterable[Mapping[str, Any]]) -> list:
    """Busiest first: the rate over the last minute, then everything published, then the type's name."""
    return sorted(rows, key=lambda r: (-r["rate"], -r["published"], r["type"]))


def order_subscribers(rows: Iterable[Mapping[str, Any]]) -> list:
    """The ones with failures, dead letters or a backlog first, then the busiest (rate, then everything delivered), then the key."""
    def attention(r: Mapping[str, Any]) -> int:
        return 1 if (r["failed"] > 0 or r["dead"] > 0 or r["pending"] > 0) else 0

    return sorted(rows, key=lambda r: (-attention(r), -r["rate"], -r["delivered"], r["key"]))


def stats_answer(types: Iterable[Mapping[str, Any]], subscribers: Iterable[Mapping[str, Any]], limits: Mapping[str, Any]) -> dict:
    """The ``types`` and ``subscribers`` of ``GET /events/stats``: the first ``n`` of each order.  ``includeInternal: False`` leaves the declared
    internal types out of the rows (the totals still count them)."""
    rows = [t for t in types if not t.get("internal")] if limits.get("includeInternal") is False else types
    return {"types": order_types(rows)[: limits["types"]], "subscribers": order_subscribers(subscribers)[: limits["subscribers"]]}


def busiest(candidates: Iterable[Mapping[str, Any]], n: int = BUSIEST_PER_INTERVAL) -> list:
    """The busiest keys of one interval: activity first, then backlog, then the name; only those with something to show."""
    live = [c for c in candidates if c["activity"] > 0 or c["backlog"] > 0]
    live.sort(key=lambda c: (-c["activity"], -c["backlog"], c["name"]))
    return live[:n]


def busiest_tiered(tiers: Iterable[Iterable[Mapping[str, Any]]], n: int = BUSIEST_PER_INTERVAL) -> list:
    """The busiest keys of one interval across tiers: the first tier takes what it can (its own busiest order, at most ``n``), the next only what is
    left.  Types use declared non-internal, then declared internal, then undeclared (contract 27 and 30)."""
    out: list = []
    for tier in tiers:
        out.extend(busiest(tier, max(0, n - len(out))))
    return out


# ---------------------------------------------------------------------------------------------------------------------
# Counters
# ---------------------------------------------------------------------------------------------------------------------


class TypeCounter:
    __slots__ = ("type", "published", "delivered", "last_published_at", "sp", "sd", "ring", "used")

    def __init__(self, type_: str) -> None:
        self.type = type_
        self.published = 0
        self.delivered = 0
        self.last_published_at = 0.0
        #: Counts at the previous sample, to get the interval's.
        self.sp = 0
        self.sd = 0
        #: The published counts of the latest intervals (the rate).
        self.ring: list = []
        self.used = 0


class SubscriberCounter:
    __slots__ = ("key", "meta", "delivered", "failed", "retried", "dead_lettered", "last_delivered_at", "last_failed_at", "last_error", "sd", "sf", "ring", "used")

    def __init__(self, key: str, meta: dict) -> None:
        self.key = key
        self.meta = meta
        self.delivered = 0
        self.failed = 0
        self.retried = 0
        self.dead_lettered = 0
        self.last_delivered_at = 0.0
        self.last_failed_at = 0.0
        self.last_error: Optional[str] = None
        self.sd = 0
        self.sf = 0
        self.ring: list = []
        self.used = 0


def _push_ring(ring: list, value: int) -> None:
    ring.append(value)
    if len(ring) > RATE_INTERVALS:
        del ring[0]


class _Lru:
    """A dict of at most ``limit`` entries, the least recently used leaving.  Every use stamps the entry with a counter (no reordering on the hot
    path); past the limit the oldest tenth leaves at once, so a flood of one-off keys costs one scan per 10% of the limit."""

    def __init__(self, limit: int) -> None:
        self._map: dict = {}
        self._tick = 0
        self._limit = limit

    def use(self, key: str) -> Any:
        v = self._map.get(key)
        if v is not None:
            self._tick += 1
            v.used = self._tick
        return v

    def set(self, key: str, v: Any) -> None:
        self._tick += 1
        v.used = self._tick
        self._map[key] = v
        if len(self._map) > self._limit:
            drop = len(self._map) - self._limit + math.ceil(self._limit / 10)
            for k, _ in sorted(self._map.items(), key=lambda kv: kv[1].used)[:drop]:
                del self._map[k]

    def peek(self, key: str) -> Any:
        return self._map.get(key)

    def values(self) -> list:
        return list(self._map.values())

    def __len__(self) -> int:
        return len(self._map)

    def clear(self) -> None:
        self._map.clear()


class CliEventStats:
    """The event numbers of this copy.  ``clock`` answers epoch seconds (``time.time``); tests move it."""

    def __init__(self, clock: Optional[Callable[[], float]] = None) -> None:
        self.clock: Callable[[], float] = clock or time.time
        self.since = self.clock()
        self._types = _Lru(MAX_COUNTED_TYPES)
        self._subs = _Lru(MAX_COUNTED_SUBSCRIBERS)
        #: Says whether a type is declared (in the catalog); without it every type counts as declared.  Declared types are bounded by the catalog; a
        #: publisher's invented ones are not.
        self.declared: Optional[Callable[[str], bool]] = None
        #: Says whether a type is declared with the audience ``internal``; without it no type is internal.
        self.internal: Optional[Callable[[str], bool]] = None
        self._undeclared: dict[str, TypeCounter] = {}
        self._other_undeclared: Optional[TypeCounter] = None
        self.published = 0
        self.delivered = 0
        self.failed = 0
        self._sp = self._sd = self._sf = 0
        self._ring_published: list = []
        self._ring_delivered: list = []
        self._ring_failed: list = []
        self.sockets_sent = 0
        self.sockets_dropped = 0
        self._total_gauges = {"pending": 0, "inFlight": 0, "dead": 0}
        self._total_series = StatsSeries()
        self._type_series: dict[str, StatsSeries] = {}
        self._sub_series: dict[str, StatsSeries] = {}
        self._task: Optional["asyncio.Task"] = None

    # ---- counting (the hot paths: integer increments and one dict lookup) ------------------------------------------

    def _counter_of(self, type_: str) -> TypeCounter:
        """The counter of a type, created on first use: declared types in the LRU, undeclared ones in a small set of their own, then one shared bucket (contract 30)."""
        if self.declared is not None and not self.declared(type_):
            known = self._undeclared.get(type_)
            if known is not None:
                return known
            if len(self._undeclared) < MAX_UNDECLARED_TYPES:
                c = self._undeclared[type_] = TypeCounter(type_)
                return c
            if self._other_undeclared is None:
                self._other_undeclared = TypeCounter(OTHER_UNDECLARED_TYPE)
            return self._other_undeclared
        c = self._types.use(type_)
        if c is None:
            # Created by a publish, or by a delivery of an event published on another copy
            c = TypeCounter(type_)
            self._types.set(type_, c)
        return c

    def publish(self, type_: str) -> None:
        self.published += 1
        c = self._counter_of(type_)
        c.published += 1
        c.last_published_at = self.clock()

    def type_delivered(self, type_: str) -> None:
        """An event of ``type_`` was handed to a subscriber of this copy (a handler or a group)."""
        self.delivered += 1
        self._counter_of(type_).delivered += 1

    def subscriber(self, key: str, meta: dict) -> SubscriberCounter:
        """The counter of a subscriber key (created from ``meta`` the first time; ``meta`` is not copied)."""
        c = self._subs.use(key)
        if c is None:
            c = SubscriberCounter(key, meta)
            self._subs.set(key, c)
        return c

    def delivered_to(self, counter: SubscriberCounter) -> None:
        counter.delivered += 1
        counter.last_delivered_at = self.clock()

    def failed_for(self, counter: SubscriberCounter, error: Optional[str] = None) -> None:
        counter.failed += 1
        counter.last_failed_at = self.clock()
        self.failed += 1
        if error is not None:
            counter.last_error = error[:MAX_ERROR_CHARS]

    def retried_for(self, counter: SubscriberCounter) -> None:
        counter.retried += 1

    def dead_for(self, counter: SubscriberCounter) -> None:
        counter.dead_lettered += 1

    # ---- reading ---------------------------------------------------------------------------------------------------

    @property
    def type_count(self) -> int:
        return len(self._types) + len(self._undeclared) + (1 if self._other_undeclared is not None else 0)

    @property
    def subscriber_count(self) -> int:
        return len(self._subs)

    def type_counter(self, type_: str) -> Optional[TypeCounter]:
        if type_ == OTHER_UNDECLARED_TYPE and self._other_undeclared is not None:
            return self._other_undeclared
        found = self._types.peek(type_)
        return found if found is not None else self._undeclared.get(type_)

    def subscriber_counter(self, key: str) -> Optional[SubscriberCounter]:
        return self._subs.peek(key)

    def all_types(self) -> list:
        return [*self._types.values(), *self._undeclared.values(), *([self._other_undeclared] if self._other_undeclared is not None else [])]

    def all_subscribers(self) -> list:
        return self._subs.values()

    def totals(self) -> dict:
        return {
            "published": self.published, "delivered": self.delivered, "failed": self.failed,
            "rates": {"published": rate_of(self._ring_published), "delivered": rate_of(self._ring_delivered), "failed": rate_of(self._ring_failed)},
        }

    def type_row(self, c: TypeCounter) -> dict:
        row = {"type": c.type, "published": c.published, "delivered": c.delivered, "rate": rate_of(c.ring)}
        if c.last_published_at:
            row["lastPublishedAt"] = iso(c.last_published_at)
        return row

    # ---- the sampler -----------------------------------------------------------------------------------------------

    def start(self, sample_input: Callable[[], Awaitable[dict]], interval_seconds: float = STATS_INTERVAL_SECONDS) -> None:
        """Starts the sampler task of the running loop (once).  A tick that fails is logged and the next one still runs: the loop never ends by itself."""
        if self._task is not None and not self._task.done():
            return

        async def run() -> None:
            while True:
                await asyncio.sleep(interval_seconds)
                try:
                    self.sample(await sample_input())
                except asyncio.CancelledError:
                    raise
                except Exception as err:  # noqa: BLE001 - the numbers are best effort, the sampler is not
                    logger.warning("events: the stats sampler failed one tick: %s", err or type(err).__name__)

        self._task = asyncio.get_running_loop().create_task(run())

    async def stop(self) -> None:
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    def sample(self, input_: Mapping[str, Any]) -> None:
        """One tick: a point for the totals and for the busiest types and subscribers of the interval; counters keep what they had.  ``input_`` holds
        ``now`` (epoch seconds) and ``gauges`` (``{key: {"pending", "inFlight", "dead"}}`` per subscriber key that is a group)."""
        t = int(input_["now"])
        gauges: Mapping[str, Mapping[str, int]] = input_.get("gauges") or {}
        pending = in_flight = dead = 0
        for g in gauges.values():
            pending += g["pending"]
            in_flight += g["inFlight"]
            dead += g["dead"]
        self._total_gauges = {"pending": pending, "inFlight": in_flight, "dead": dead}
        dp, dd, df = self.published - self._sp, self.delivered - self._sd, self.failed - self._sf
        self._sp, self._sd, self._sf = self.published, self.delivered, self.failed
        _push_ring(self._ring_published, dp)
        _push_ring(self._ring_delivered, dd)
        _push_ring(self._ring_failed, df)
        self._total_series.add([t, dp, dd, df, pending, in_flight, dead])
        self._total_series.compact(t)

        public_types: list = []
        internal_types: list = []
        undeclared_types: list = []
        for c in self.all_types():
            p, d = c.published - c.sp, c.delivered - c.sd
            c.sp, c.sd = c.published, c.delivered
            _push_ring(c.ring, p)
            if not p and not d:
                continue
            # Declared types come first in the busiest list, the server's own (internal) ones after them: invented ones only fill what is left (contract 27, 30)
            declared_type = self._types.peek(c.type) is c
            candidate = {"name": c.type, "activity": p + d, "backlog": 0, "dp": p, "dd": d}
            if not declared_type:
                undeclared_types.append(candidate)
            elif self.internal is not None and self.internal(c.type):
                internal_types.append(candidate)
            else:
                public_types.append(candidate)
        for b in busiest_tiered([public_types, internal_types, undeclared_types]):
            self._record(self._type_series, b["name"], [t, b["dp"], b["dd"], 0, 0, 0, 0])

        sub_candidates = []
        for c in self._subs.values():
            d, f = c.delivered - c.sd, c.failed - c.sf
            c.sd, c.sf = c.delivered, c.failed
            _push_ring(c.ring, d)
            g = gauges.get(c.key)
            backlog = g["pending"] + g["inFlight"] + g["dead"] if g else 0
            if d or f or backlog:
                sub_candidates.append({"name": c.key, "activity": d + f, "backlog": backlog, "dd": d, "df": f, "g": g})
        for b in busiest(sub_candidates):
            g = b["g"]
            self._record(self._sub_series, b["name"], [t, 0, b["dd"], b["df"], g["pending"] if g else 0, g["inFlight"] if g else 0, g["dead"] if g else 0])
        self._trim(self._type_series, t)
        self._trim(self._sub_series, t)

    @staticmethod
    def _record(series: dict, name: str, p: list) -> None:
        s = series.get(name)
        if s is None:
            s = series[name] = StatsSeries()
        s.add(p)

    @staticmethod
    def _trim(series: dict, t: int) -> None:
        """Compacts every series, drops the empty ones, and keeps at most ``MAX_SERIES`` (the ones with the oldest newest point leave)."""
        for name in list(series):
            series[name].compact(t)
            if len(series[name]) == 0:
                del series[name]
        if len(series) > MAX_SERIES:
            order = sorted(series.items(), key=lambda kv: (kv[1].last_t, kv[0]))
            for name, _ in order[: len(series) - MAX_SERIES]:
                del series[name]

    # ---- history ---------------------------------------------------------------------------------------------------

    @property
    def gauges(self) -> dict:
        return self._total_gauges

    def has_series(self, kind: str, name: str) -> bool:
        return name in (self._type_series if kind == "type" else self._sub_series)

    def history(self, kind: str, name: Optional[str], window: Mapping[str, int]) -> Optional[list]:
        """The points of the totals (``kind`` ``total``), a type or a subscriber for the window; ``None`` when that series does not exist."""
        series = self._total_series if kind == "total" else (self._type_series if kind == "type" else self._sub_series).get(name or "")
        return None if series is None else series.range(window["from"], window["to"], window["step"])

    def reset(self) -> None:
        self._types.clear()
        self._undeclared.clear()
        self._other_undeclared = None
        self._subs.clear()
        self._type_series.clear()
        self._sub_series.clear()
