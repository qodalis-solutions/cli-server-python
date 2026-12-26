"""``GET /flows/stats`` (contract 25.1): the answer assembled from the grouped rows a store reads (:meth:`FlowsStore.run_stats`).  A port of the Node
``stats.ts``: the same ordering, rounding (``avg`` half up) and cut to ten, with whole numbers as integers."""

from __future__ import annotations

import math
from datetime import datetime, timedelta, timezone
from functools import cmp_to_key
from typing import Any, Optional

from .clock import iso_utc
from .store import STATS_SAMPLE_LIMIT, FlowsStore, Record

__all__ = ["DEFAULT_STATS_RANGE", "STATS_RANGES", "bucket_start", "flow_stats"]

#: The ranges of ``GET /flows/stats``: the width of the range and of its buckets.
STATS_RANGES = {"1h": {"ms": 3_600_000, "bucketSeconds": 60}, "24h": {"ms": 86_400_000, "bucketSeconds": 3600}, "7d": {"ms": 604_800_000, "bucketSeconds": 3600}}
DEFAULT_STATS_RANGE = "24h"
TOP = 10
_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


def to_ms(moment: datetime) -> int:
    """Whole milliseconds since the epoch (integers: no floating point rounding)."""
    delta = moment.astimezone(timezone.utc) - _EPOCH
    return (delta.days * 86400 + delta.seconds) * 1000 + delta.microseconds // 1000


def from_ms(ms: int) -> str:
    return iso_utc(_EPOCH + timedelta(milliseconds=ms))


def parse_ms(text: str) -> int:
    return to_ms(datetime.fromisoformat(text.replace("Z", "+00:00")))


def bucket_start(created_at: str, bucket_seconds: int) -> str:
    """The start of the bucket (a boundary of ``bucket_seconds``) a run created at ``created_at`` falls in."""
    width = bucket_seconds * 1000
    return from_ms(parse_ms(created_at) // width * width)


def _text(value: str) -> bytes:
    # Node compares strings by UTF-16 code unit
    return value.encode("utf-16-be", "surrogatepass")


def _worse(a: Record, b: Record) -> int:
    if a["failed"] != b["failed"]:
        return b["failed"] - a["failed"]
    if a["lastFailedAt"] != b["lastFailedAt"]:
        return -1 if a["lastFailedAt"] > b["lastFailedAt"] else 1
    return -1 if _text(a["flowId"]) < _text(b["flowId"]) else 1 if _text(a["flowId"]) > _text(b["flowId"]) else 0


async def flow_stats(store: FlowsStore, range_: str, now: datetime) -> Record:
    """Reads the grouped rows of the store into the answer; ``now`` is the clock's time."""
    spec = STATS_RANGES[range_]
    bucket_seconds = spec["bucketSeconds"]
    width = bucket_seconds * 1000
    # The next bucket boundary after now (a run created at this very millisecond is in the range)
    to_at = (to_ms(now) // width + 1) * width
    from_at = to_at - spec["ms"]
    from_, to = from_ms(from_at), from_ms(to_at)
    rows = await store.run_stats(from_, to, bucket_seconds, STATS_SAMPLE_LIMIT)

    counts = {"completed": 0, "failed": 0, "timedOut": 0, "cancelled": 0, "active": 0}
    for r in rows["byFlow"]:
        key = {"completed": "completed", "failed": "failed", "timed_out": "timedOut", "cancelled": "cancelled"}.get(r["status"], "active")
        counts[key] += r["runs"]

    buckets: dict[str, Record] = {}
    for t in range(from_at, to_at, width):
        at = from_ms(t)
        buckets[at] = {"at": at, "started": 0, "completed": 0, "failed": 0}
    for r in rows["byBucket"]:
        bucket = buckets.get(r["at"])
        if bucket is None:
            continue
        bucket["started"] += r["runs"]
        if r["status"] == "completed":
            bucket["completed"] += r["runs"]
        elif r["status"] in ("failed", "timed_out"):
            bucket["failed"] += r["runs"]

    durations: list[int] = []
    per_flow: dict[str, list[int]] = {}
    for s in rows["sample"]:
        d = max(0, parse_ms(s["completedAt"]) - parse_ms(s["startedAt"]))
        durations.append(d)
        total = per_flow.setdefault(s["flowId"], [0, 0])
        total[0] += d
        total[1] += 1
    durations.sort()
    n = len(durations)
    duration: Record = {"avg": None, "p95": None, "max": None, "sample": 0} if n == 0 else {"avg": _half_up(sum(durations), n), "p95": durations[math.ceil(0.95 * n) - 1], "max": durations[n - 1], "sample": n}

    # One entry per flow id; the name is the one stored on its latest run in the range
    flows: dict[str, Record] = {}
    for r in rows["byFlow"]:
        f = flows.get(r["flowId"])
        if f is None:
            f = flows[r["flowId"]] = {"flowId": r["flowId"], "flowName": r["flowName"], "nameAt": r["lastCreatedAt"], "runs": 0, "failed": 0, "lastRunAt": r["lastCreatedAt"], "lastFailedAt": None}
        f["runs"] += r["runs"]
        if r["lastCreatedAt"] > f["lastRunAt"]:
            f["lastRunAt"] = r["lastCreatedAt"]
        if r["lastCreatedAt"] > f["nameAt"] or (r["lastCreatedAt"] == f["nameAt"] and _text(r["flowName"]) > _text(f["flowName"])):
            f["flowName"], f["nameAt"] = r["flowName"], r["lastCreatedAt"]
        if r["status"] in ("failed", "timed_out"):
            f["failed"] += r["runs"]
            if f["lastFailedAt"] is None or r["lastDoneAt"] > f["lastFailedAt"]:
                f["lastFailedAt"] = r["lastDoneAt"]
    everyone = list(flows.values())
    top = sorted(everyone, key=lambda f: (-f["runs"], _text(f["flowName"]), _text(f["flowId"])))[:TOP]
    top_flows = [{"flowId": f["flowId"], "flowName": f["flowName"], "runs": f["runs"], "failed": f["failed"], "avgMs": _avg(per_flow.get(f["flowId"])), "lastRunAt": f["lastRunAt"]} for f in top]
    worst = sorted((f for f in everyone if f["failed"] > 0), key=cmp_to_key(_worse))[:TOP]
    codes = await store.last_failure_codes([f["flowId"] for f in worst], from_, to)
    failing = [{"flowId": f["flowId"], "flowName": f["flowName"], "failed": f["failed"], "lastFailedAt": f["lastFailedAt"], "lastError": codes.get(f["flowId"])} for f in worst]

    return {
        "range": range_, "from": from_, "to": to, "bucketSeconds": bucket_seconds,
        "flows": rows["flows"],
        "now": {"running": rows["now"]["running"], "waiting": rows["now"]["waiting"], "queued": rows["now"]["queued"], "waitingSince": rows["now"]["waitingSince"]},
        "runs": {"total": sum(counts.values()), **counts},
        "durationMs": duration,
        "buckets": list(buckets.values()),
        "topFlows": top_flows,
        "failing": failing,
    }


def _half_up(total: int, n: int) -> int:
    """``Math.round(total / n)`` of the Node server: halves round up (Python's ``round`` rounds them to even)."""
    return (2 * total + n) // (2 * n)


def _avg(pair: Optional[list[int]]) -> Optional[int]:
    return None if pair is None else _half_up(pair[0], pair[1])
