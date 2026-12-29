"""The history buffer of container stats and the counter of container events behind the Docker Overview
(``GET /stats/history``, ``GET /events/summary``).  Pure: no engine, no timer, no clock; the service feeds it and the vectors in
``fixtures/overview`` drive it directly.  The rules are in ``fixtures/overview/CONTRACT.md``."""

from __future__ import annotations

import math
import re
from typing import Any, Iterable, Optional, Union

#: ``[t, cpuPercent, memBytes, memLimit, netRx, netTx, blkRead, blkWrite]``, ``t`` in whole epoch seconds.
StatsPoint = list

MAX_SERIES = 500
COMPACT_BUCKET_SECONDS = 300
_COMPACT_AFTER_SECONDS = 3600
_STEP_CANDIDATES = [60, 120, 300, 600, 900, 1800, 3600]
_MAX_POINTS_PER_SERIES = 240


class StatsInputError(Exception):
    """A bad query value: the service answers it as a 400."""

    status = 400


def effective_interval(stats_interval_seconds: Any) -> int:
    """The interval the sampler really uses: 0 is off, 1-4 are used as 5."""
    try:
        n = math.floor(float(stats_interval_seconds))
    except (TypeError, ValueError, OverflowError):
        return 0
    if n <= 0:
        return 0
    return 5 if n < 5 else n


def _whole(x: float) -> Union[int, float]:
    return int(x) if isinstance(x, float) and x.is_integer() else x


def _round2(x: float) -> Union[int, float]:
    return _whole(math.floor(x * 100 + 0.5) / 100)


def _round_int(x: float) -> int:
    return math.floor(x + 0.5)


def fold_points(start: int, points: list[StatsPoint]) -> StatsPoint:
    """Folds points of one bucket into one: means of cpu and memory (rounded), the other values of the newest point."""
    cpu: float = 0
    mem: float = 0
    last = points[0]
    for p in points:
        cpu += p[1]
        mem += p[2]
        if p[0] >= last[0]:
            last = p
    return [start, _round2(cpu / len(points)), _round_int(mem / len(points)), last[3], last[4], last[5], last[6], last[7]]


class _Stored:
    __slots__ = ("p", "raw")

    def __init__(self, p: StatsPoint, raw: bool) -> None:
        self.p = p
        #: False once the point is the result of a compaction (never folded again).
        self.raw = raw


class _Series:
    __slots__ = ("id", "name", "points")

    def __init__(self, id: str, name: str) -> None:  # noqa: A002
        self.id = id
        self.name = name
        self.points: list[_Stored] = []


def _whole_seconds(value: Any, name: str) -> Optional[int]:
    """Whole seconds from a number or the text of a query value; ``None`` when absent."""
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        raise StatsInputError(f"{name} must be a whole number of seconds")
    if isinstance(value, (int, float)):
        if isinstance(value, float) and not value.is_integer():
            raise StatsInputError(f"{name} must be a whole number of seconds")
        return int(value)
    if not isinstance(value, str) or not re.fullmatch(r"-?[0-9]+", value):
        raise StatsInputError(f"{name} must be a whole number of seconds")
    return int(value)


def _by_name_then_id(name: str, id: str) -> tuple[str, str]:  # noqa: A002
    return (name, id)


class StatsHistory:
    """The history of one host: one series per container id."""

    def __init__(self, history_hours: float) -> None:
        self._history_hours = history_hours
        self._series: dict[str, _Series] = {}

    @property
    def series_count(self) -> int:
        return len(self._series)

    def record(self, t: int, samples: Iterable[dict[str, Any]]) -> None:
        """Adds one point per sample at ``t`` (a container beyond ``MAX_SERIES`` series is not tracked)."""
        for s in samples:
            record = self._series.get(s["id"])
            if record is None:
                if len(self._series) >= MAX_SERIES:
                    continue
                record = _Series(s["id"], s["name"])
                self._series[s["id"]] = record
            record.name = s["name"]
            record.points.append(_Stored(
                [t, s["cpuPercent"], s["memoryBytes"], s["memoryLimitBytes"], s["netRxBytes"], s["netTxBytes"], s["blockReadBytes"], s["blockWriteBytes"]],
                True,
            ))

    def compact(self, now: int) -> None:
        """Folds the whole 300 s buckets that ended more than an hour before ``now``, once."""
        limit = now - _COMPACT_AFTER_SECONDS
        for record in self._series.values():
            out: list[_Stored] = []
            group: list[StatsPoint] = []
            group_start = 0

            def flush() -> None:
                nonlocal group
                if group:
                    out.append(_Stored(fold_points(group_start, group), False))
                group = []

            for stored in record.points:
                start = math.floor(stored.p[0] / COMPACT_BUCKET_SECONDS) * COMPACT_BUCKET_SECONDS
                if stored.raw and start + COMPACT_BUCKET_SECONDS <= limit:
                    if group and start != group_start:
                        flush()
                    group_start = start
                    group.append(stored.p)
                else:
                    flush()
                    out.append(stored)
            flush()
            record.points = out

    def drop(self, now: int) -> None:
        """Drops the points older than the history and the series left without points."""
        limit = now - self._history_hours * 3600
        for id_ in list(self._series):
            record = self._series[id_]
            record.points = [s for s in record.points if s.p[0] >= limit]
            if not record.points:
                del self._series[id_]

    def tick(self, t: int, samples: Iterable[dict[str, Any]]) -> None:
        """One tick: record, then compact and drop with ``now`` = ``t``."""
        self.record(t, samples)
        self.compact(t)
        self.drop(t)

    def clear(self) -> None:
        self._series.clear()

    def answer(self, query: dict[str, Any], now: int, interval_seconds: Any) -> dict[str, Any]:
        """The answer of ``GET /stats/history`` (without ``host``).  ``query``: ``ids`` (list), ``from``, ``to``, ``step``."""
        interval = effective_interval(interval_seconds)
        from_raw = _whole_seconds(query.get("from"), "from")
        to_raw = _whole_seconds(query.get("to"), "to")
        explicit_step = _whole_seconds(query.get("step"), "step")
        if explicit_step is not None and (explicit_step < 1 or explicit_step > 86400):
            raise StatsInputError("step must be a whole number of seconds from 1 to 86400")
        to = now if to_raw is None else to_raw
        from_ = to - 3600 if from_raw is None else from_raw
        if from_ >= to:
            raise StatsInputError("from must be before to")
        from_ = max(from_, now - self._history_hours * 3600)
        if explicit_step is not None:
            step = explicit_step
        else:
            step = next((s for s in [interval or 30, *_STEP_CANDIDATES] if (to - from_) / s <= _MAX_POINTS_PER_SERIES), 3600)
        base = {"intervalSeconds": interval, "from": _whole(from_), "to": to, "step": step}
        if not interval:
            return {"enabled": False, **base, "series": [], "totals": []}

        ids = query.get("ids")
        wanted = list(ids) if ids else None

        def matches(record: _Series) -> bool:
            return wanted is None or any(record.id == ref or (len(ref) >= 12 and record.id.startswith(ref)) or record.name == ref for ref in wanted)

        series: list[dict[str, Any]] = []
        totals_by_bucket: dict[int, list[StatsPoint]] = {}
        for record in self._series.values():
            folded = self._fold_range(record, from_, to, step)
            if not folded:
                continue
            for p in folded:
                totals_by_bucket.setdefault(p[0], []).append(p)
            if matches(record):
                series.append({"id": record.id, "name": record.name, "points": folded})
        series.sort(key=lambda s: _by_name_then_id(s["name"], s["id"]))
        totals: list[StatsPoint] = []
        for t in sorted(totals_by_bucket):
            total: list = [t, 0, 0, 0, 0, 0, 0, 0]
            for p in totals_by_bucket[t]:
                for i in (1, 2, 4, 5, 6, 7):
                    total[i] += p[i]
            total[1] = _round2(total[1])
            totals.append(total)
        return {"enabled": True, **base, "series": series, "totals": totals}

    @staticmethod
    def _fold_range(record: _Series, from_: int, to: int, step: int) -> list[StatsPoint]:
        buckets: dict[int, list[StatsPoint]] = {}
        for stored in record.points:
            p = stored.p
            if p[0] < from_ or p[0] > to:
                continue
            buckets.setdefault(math.floor(p[0] / step) * step, []).append(p)
        return [fold_points(start, buckets[start]) for start in sorted(buckets)]


# ---------------------------------------------------------------------------------------------------------
# Events
# ---------------------------------------------------------------------------------------------------------

EVENT_ACTIONS = ["start", "stop", "die", "oom", "restart", "health_status"]
MAX_SUMMARY_CONTAINERS = 20


def counted_action(action: str) -> Optional[str]:
    """The counted action of an event's action text, or ``None`` when it is not counted."""
    if action in ("start", "stop", "die", "restart", "oom"):
        return action
    if action.startswith("health_status"):
        return "health_status"
    return None


def _zero() -> dict[str, int]:
    return {a: 0 for a in EVENT_ACTIONS}


class EventCounter:
    """Per host and per hour (UTC), the container events by action, and per container the same counts."""

    def __init__(self, history_hours: float) -> None:
        self._history_hours = history_hours
        #: hour -> (total counts, container id -> counts)
        self._hours: dict[int, tuple[dict[str, int], dict[str, dict[str, int]]]] = {}
        self._names: dict[str, str] = {}

    def add(self, events: Iterable[dict[str, Any]], hidden: Iterable[str] = ()) -> None:
        """Counts the container events that are of a counted action and not of a hidden container."""
        hidden_ids = set(hidden)
        for e in events:
            if e["type"] != "container" or e["id"] in hidden_ids:
                continue
            action = counted_action(e["action"])
            if action is None:
                continue
            hour = math.floor(e["time"] / 3600) * 3600
            record = self._hours.get(hour)
            if record is None:
                record = (_zero(), {})
                self._hours[hour] = record
            record[0][action] += 1
            own = record[1].setdefault(e["id"], _zero())
            own[action] += 1
            self._names[e["id"]] = (e.get("attributes") or {}).get("name") or ""

    def drop(self, now: int) -> None:
        """Drops the hours older than the history (the window is ``history_hours`` hours ending with the hour of ``now``)."""
        oldest = math.floor(now / 3600) * 3600 - (self._history_hours - 1) * 3600
        for hour in [h for h in self._hours if h < oldest]:
            del self._hours[hour]
        alive = {id_ for _, containers in self._hours.values() for id_ in containers}
        for id_ in [i for i in self._names if i not in alive]:
            del self._names[id_]

    def clear(self) -> None:
        self._hours.clear()
        self._names.clear()

    def summary(self, now: int, hours: int) -> dict[str, Any]:
        """The answer of ``GET /events/summary`` (without ``host``) for the last ``hours`` hours."""
        current = math.floor(now / 3600) * 3600
        first = current - (hours - 1) * 3600
        buckets: list[dict[str, Any]] = []
        per_container: dict[str, dict[str, int]] = {}
        for hour in range(first, current + 1, 3600):
            record = self._hours.get(hour)
            buckets.append({"t": hour, **(record[0] if record else _zero())})
            if record is None:
                continue
            for id_, counts in record[1].items():
                total = per_container.setdefault(id_, _zero())
                for a in EVENT_ACTIONS:
                    total[a] += counts[a]
        containers = [{"id": id_, "name": self._names.get(id_, ""), **counts} for id_, counts in per_container.items()]
        containers.sort(key=lambda c: (-c["oom"], -c["die"], -c["restart"], c["name"], c["id"]))
        return {
            "hours": hours, "from": first, "to": current + 3600, "step": 3600, "actions": list(EVENT_ACTIONS),
            "buckets": buckets, "containers": containers[:MAX_SUMMARY_CONTAINERS],
        }


def parse_summary_hours(value: Any, limit: int, default_hours: int) -> int:
    """``hours`` of ``GET /events/summary``: a whole number from 1 to ``limit`` (absent: ``default_hours`` or ``limit`` when lower)."""
    if value is None or value == "":
        return min(default_hours, limit)
    error = StatsInputError(f"hours must be a whole number from 1 to {limit}")
    if isinstance(value, bool):
        raise error
    if isinstance(value, (int, float)):
        n = value
    elif isinstance(value, str) and re.fullmatch(r"[0-9]+", value):
        n = int(value)
    else:
        raise error
    if isinstance(n, float) and not n.is_integer():
        raise error
    if n < 1 or n > limit:
        raise error
    return int(n)
