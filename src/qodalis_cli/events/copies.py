"""Every copy is visible (contract 29.1): the heartbeat each copy broadcasts, the last heartbeat of every copy kept for two minutes, the event numbers and
group consumers summed over the copies, and the problems found in the set (a group nobody consumes, work nobody runs, copies that differ).

A heartbeat arrives over the events transport from another process, so it is untrusted data: it is validated, dropped when malformed or over 64 KB, its
lists are cut, and its text is never logged or rendered raw.  Times of the problem tracker are milliseconds; the service's clock answers epoch seconds."""

from __future__ import annotations

import asyncio
import json
import logging
import math
import re
import socket
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable, Iterable, Mapping, Optional

from qodalis_cli_server_abstractions.events import CliEvent

logger = logging.getLogger(__name__)

#: The internal broadcast every copy publishes (contract 29.1).
HEARTBEAT_EVENT = "server:heartbeat"
#: A warning or error line another copy forwards (contract 29.1).
LOG_REMOTE_EVENT = "log:remote"
HEARTBEAT_SECONDS = 15
#: How long the last heartbeat of a copy is kept.
COPY_TTL_SECONDS = 120
#: Copies remembered (a peer cannot grow the memory by inventing instance ids).
MAX_COPIES = 200
MAX_HEARTBEAT_BYTES = 65_536
#: A problem is reported only after it held this long, and never in this time after this copy started.
PROBLEM_GRACE_MS = 60_000
#: The lists inside one heartbeat (longer ones are cut).
HEARTBEAT_LIMITS = {"text": 200, "plugins": 200, "groups": 200, "health": 50, "types": 50}
COPY_ROLES = ("all", "web", "worker")

#: Control characters, plus the format characters that reverse or hide text: soft hyphen, the Arabic letter mark, zero-width and bidirectional marks and
#: overrides, line and paragraph separators, word joiners, the byte order mark and the interlinear annotation marks.
_CONTROL = re.compile("[\u0000-\u001f\u007f-\u009f\u00ad\u061c\u180e\u200b-\u200f\u2028-\u202e\u2060-\u206f\ufeff\ufff9-\ufffb]")
#: The largest number a peer's count or a sum may be (2^53 - 1: what every client can hold exactly).
MAX_SAFE = 2**53 - 1


def clean_peer_text(value: Any, max_chars: int = HEARTBEAT_LIMITS["text"]) -> str:
    """Text from a peer: no control characters, at most ``max_chars`` characters."""
    return _CONTROL.sub(" ", value).strip()[:max_chars] if isinstance(value, str) else ""


def _is_number(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) and v >= 0


def _count(v: Any) -> int:
    return min(math.floor(v), MAX_SAFE) if _is_number(v) else 0


def _or_none(v: Any) -> Any:
    return min(v, MAX_SAFE) if _is_number(v) else None


def _add(a: int, b: int) -> int:
    return min(a + b, MAX_SAFE)


def _flag(v: Any) -> Optional[bool]:
    return v if isinstance(v, bool) else None


def _list(v: Any) -> list:
    return v if isinstance(v, list) else []


def _objects(v: Any) -> list:
    return [x for x in _list(v) if isinstance(x, dict)]


_ISO = re.compile(r"^(\d{4})-(\d{2})-(\d{2})(?:[T ](\d{2}):(\d{2})(?::(\d{2})(?:[.,](\d{1,9}))?)?)?\s*(Z|[+-]\d{2}:?\d{2})?$", re.IGNORECASE)


def parse_time_ms(text: str) -> Optional[int]:
    """An ISO 8601 time as epoch milliseconds, ``None`` when it is not one (a date without a time is UTC, as ``Date.parse`` reads it)."""
    m = _ISO.match(text.strip())
    if not m:
        return None
    year, month, day, hour, minute, second, fraction, zone = m.groups()
    try:
        tz = timezone.utc
        if zone and zone.upper() != "Z":
            sign = 1 if zone[0] == "+" else -1
            digits = zone[1:].replace(":", "")
            from datetime import timedelta

            tz = timezone(sign * timedelta(hours=int(digits[:2]), minutes=int(digits[2:])))
        moment = datetime(int(year), int(month), int(day), int(hour or 0), int(minute or 0), int(second or 0), tzinfo=tz)
    except (ValueError, OverflowError):
        return None
    millis = int(((fraction or "0") + "000")[:3])
    return math.floor(moment.timestamp()) * 1000 + millis


def iso_ms(ms: float) -> str:
    """``2026-12-26T10:00:00.000Z`` (UTC, milliseconds)."""
    whole = int(math.floor(ms))
    stamp = datetime.fromtimestamp(whole // 1000, tz=timezone.utc)
    return stamp.strftime("%Y-%m-%dT%H:%M:%S.") + f"{whole % 1000:03d}Z"


def validate_heartbeat(raw: Any, nbytes: int) -> dict:
    """What a heartbeat from a peer is, as data: the shape and the sizes are checked, text is cleaned, lists are cut to their caps, unknown fields are left
    out.  A heartbeat over 64 KB or without an instance id, role, version and start time is dropped.  ``nbytes`` is the size of the data as sent.
    Answers ``{"ok": True, "heartbeat": {...}}`` or ``{"ok": False, "reason": "too_large" | "malformed"}``."""
    if nbytes > MAX_HEARTBEAT_BYTES:
        return {"ok": False, "reason": "too_large"}
    if not isinstance(raw, dict):
        return {"ok": False, "reason": "malformed"}
    instance_id = clean_peer_text(raw.get("instanceId"), 100)
    version = clean_peer_text(raw.get("version"), 100)
    started_at_ms = parse_time_ms(clean_peer_text(raw.get("startedAt"), 40))
    role = raw.get("role")
    if not instance_id or not version or started_at_ms is None or not isinstance(role, str) or role not in COPY_ROLES:
        return {"ok": False, "reason": "malformed"}
    runs = raw["runs"] if isinstance(raw.get("runs"), dict) else {}
    status = raw["status"] if isinstance(raw.get("status"), dict) else {}
    events = raw["events"] if isinstance(raw.get("events"), dict) else {}
    groups = [
        g for g in (
            {"group": clean_peer_text(x.get("group"), 100), "delivered": _count(x.get("delivered")), "failed": _count(x.get("failed")),
             "retried": _count(x.get("retried")), "dead": _count(x.get("dead"))}
            for x in _objects(events.get("groups"))[: HEARTBEAT_LIMITS["groups"]]
        ) if g["group"]
    ]
    types = [
        t for t in (
            {"type": clean_peer_text(x.get("type"), 200), "published": _count(x.get("published"))}
            for x in _objects(events.get("types"))[: HEARTBEAT_LIMITS["types"]]
        ) if t["type"]
    ]
    health = []
    for x in _objects(raw.get("health"))[: HEARTBEAT_LIMITS["health"]]:
        entry: dict[str, Any] = {"id": clean_peer_text(x.get("id"), 100), "name": clean_peer_text(x.get("name"), 100)}
        error = clean_peer_text(x.get("error"), 300)
        if error:
            entry["error"] = error
        if entry["id"]:
            health.append(entry)
    cores = _or_none(status.get("cores"))
    return {
        "ok": True,
        "heartbeat": {
            "instanceId": instance_id,
            "role": role,
            "version": version,
            "startedAt": iso_ms(started_at_ms),
            "host": clean_peer_text(raw.get("host")),
            "plugins": [p for p in (clean_peer_text(x, 200) for x in _list(raw.get("plugins"))[: HEARTBEAT_LIMITS["plugins"]]) if p],
            "runs": {
                "jobs": _flag(runs.get("jobs")), "flows": _flag(runs.get("flows")), "outbox": _flag(runs.get("outbox")),
                "groups": [g for g in (clean_peer_text(x, 100) for x in _list(runs.get("groups"))[: HEARTBEAT_LIMITS["groups"]]) if g],
            },
            "health": health,
            "status": {"cpu": _or_none(status.get("cpu")), **({"cores": math.floor(cores)} if cores is not None else {}), "memory": _or_none(status.get("memory"))},
            "events": {"published": _count(events.get("published")), "delivered": _count(events.get("delivered")), "failed": _count(events.get("failed")),
                       "groups": groups, "types": types},
        },
    }


def sum_events(heartbeats: Iterable[Mapping[str, Any]]) -> dict:
    """The event numbers of the given copies added together (``GET /events/stats``; with one heartbeat, that copy's numbers).  ``groups`` and ``types``
    are dicts keyed by name, in the order first seen."""
    total: dict[str, Any] = {"published": 0, "delivered": 0, "failed": 0, "groups": {}, "types": {}}
    for hb in heartbeats:
        events = hb["events"]
        total["published"] = _add(total["published"], events["published"])
        total["delivered"] = _add(total["delivered"], events["delivered"])
        total["failed"] = _add(total["failed"], events["failed"])
        for g in events["groups"]:
            at = total["groups"].setdefault(g["group"], {"group": g["group"], "delivered": 0, "failed": 0, "retried": 0, "dead": 0})
            for name in ("delivered", "failed", "retried", "dead"):
                at[name] = _add(at[name], g[name])
        for t in events["types"]:
            total["types"][t["type"]] = _add(total["types"].get(t["type"], 0), t["published"])
    return total


def consumers_of(heartbeats: Iterable[Mapping[str, Any]], group: str) -> int:
    """How many of the copies consume the group."""
    return sum(1 for h in heartbeats if group in h["runs"]["groups"])


_RUN_KINDS = (
    ("jobs_not_run", "jobs", "No copy runs the jobs scheduler"),
    ("flows_not_run", "flows", "No copy runs the flows worker"),
    ("outbox_not_run", "outbox", "No copy relays the event outbox"),
)


def problem_conditions(copies: list, backlog: Iterable[str]) -> list:
    """The conditions that hold now (before any waiting): ``{"kind", "key", "title", "detail"}`` each."""
    out: list = []
    for group in sorted(set(backlog)):
        if consumers_of(copies, group) == 0:
            out.append({"kind": "no_consumer", "key": f"no_consumer:{group}", "title": f"No copy consumes {group}",
                        "detail": f"The group {group} has events waiting and no copy consumes it"})
    for kind, run, title in _RUN_KINDS:
        mounted = [c for c in copies if c["runs"].get(run) is not None]
        if mounted and not any(c["runs"].get(run) is True for c in mounted):
            out.append({"kind": kind, "key": kind, "title": title, "detail": f"{len(mounted)} of {len(copies)} copies have the plugin and none of them runs it"})
    versions = sorted({c["version"] for c in copies})
    if len(versions) > 1:
        out.append({"kind": "versions", "key": "versions", "title": "Copies run different versions", "detail": ", ".join(versions)})
    sets = {",".join(sorted(c["plugins"])) for c in copies}
    if len(sets) > 1:
        owned = [set(c["plugins"]) for c in copies]
        differing = sorted(p for p in {p for c in copies for p in c["plugins"]} if any(p not in s for s in owned))
        out.append({"kind": "plugin_sets", "key": "plugin_sets", "title": "Copies have different plugins", "detail": ", ".join(differing[:20])})
    return out


class ProblemTracker:
    """Reports a problem only after it held for 60 seconds without a break, and not in the first 60 seconds after this copy started (the other copies'
    heartbeats have not all arrived yet).  While suppressed nothing is reported and every wait starts again."""

    def __init__(self, grace_ms: float = PROBLEM_GRACE_MS) -> None:
        self._grace = grace_ms
        self._first_seen: dict[str, float] = {}
        self._latest: list = []

    def observe(self, now: float, started_at: float, suppressed: bool, copies: list, backlog: Iterable[str]) -> list:
        """``now`` and ``started_at`` in milliseconds; ``suppressed``: the events service fails or the transport does not answer, so what the heartbeats
        say is not to be trusted."""
        if suppressed:
            self._first_seen.clear()
            self._latest = []
            return self._latest
        conditions = problem_conditions(copies, backlog)
        keys = {c["key"] for c in conditions}
        for key in [k for k in self._first_seen if k not in keys]:
            del self._first_seen[key]
        reported = []
        for c in conditions:
            since = self._first_seen.setdefault(c["key"], now)
            if now - since >= self._grace and now - started_at >= self._grace:
                reported.append({**c, "since": since})
        self._latest = reported
        return reported

    def current(self) -> list:
        return self._latest


@dataclass
class CopiesSource:
    """What a copy says about itself, from the host."""

    version: str
    plugins: Callable[[], list]
    runs: Callable[[], dict]
    failing: Callable[[], list]
    status: Callable[[], dict]
    #: The events service is failing now.
    events_failing: Callable[[], bool] = lambda: False
    #: Reports a problem as a health entry (failing) or its end (``failing`` False).
    report: Optional[Callable[[str, str, bool, Optional[str]], None]] = None
    role: str = "all"
    host: Optional[str] = None


@dataclass
class _Seen:
    heartbeat: dict
    at: float


class CopiesService:
    """Keeps the last heartbeat of every copy, publishes this copy's, and finds what is wrong with the set (contract 29.1).  The heartbeat runs on an asyncio
    task of the running loop (started by :meth:`start`, cancelled by :meth:`stop`); ``clock`` answers epoch seconds and ``sleep`` waits between beats, so
    tests move both."""

    def __init__(
        self,
        bus: Any,
        source: CopiesSource,
        clock: Optional[Callable[[], float]] = None,
        sleep: Optional[Callable[[float], Awaitable[Any]]] = None,
        heartbeat_seconds: float = HEARTBEAT_SECONDS,
    ) -> None:
        self.bus = bus
        self.source = source
        self._clock = clock or time.time
        self._sleep = sleep or asyncio.sleep
        self._heartbeat_seconds = heartbeat_seconds
        self._seen: dict[str, _Seen] = {}
        self._tracker = ProblemTracker()
        self._task: Optional["asyncio.Task"] = None
        self._unsubscribe: Optional[Callable[[], None]] = None
        self._started_at = self._now_ms()
        self._dropped = 0
        self._reported_keys: set = set()
        self._lock: Optional[asyncio.Lock] = None
        self._last_error: Optional[str] = None
        #: What the source said about this copy at the last beat (the CPU is a share over the last interval, so it is sampled once per beat and kept).
        self._status: Optional[dict] = None
        self.host = clean_peer_text(source.host if source.host is not None else socket.gethostname())
        if hasattr(bus, "consumers_of"):
            bus.consumers_of = self.consumers_of

    def _now_ms(self) -> float:
        return self._clock() * 1000

    # ---- life -------------------------------------------------------------------------------------------------------

    def start(self) -> None:
        """Starts listening to the other copies and sending this copy's heartbeat (needs a running loop)."""
        if self._task is not None and not self._task.done():
            return
        self._started_at = self._now_ms()
        if self._unsubscribe is None:
            self._unsubscribe = self.bus.subscribe_unlisted(HEARTBEAT_EVENT, self._receive)
        self._task = asyncio.get_running_loop().create_task(self._run())

    async def stop(self) -> None:
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        unsubscribe, self._unsubscribe = self._unsubscribe, None
        if unsubscribe is not None:
            unsubscribe()

    async def _run(self) -> None:
        # A beat that fails is logged and the next one still runs: the loop never ends by itself (contract 23)
        while True:
            try:
                await self.tick()
            except asyncio.CancelledError:
                raise
            except Exception as err:  # noqa: BLE001
                self._log_failure(err)
            await self._sleep(self._heartbeat_seconds)

    def _log_failure(self, err: BaseException) -> None:
        text = f"{type(err).__name__}"
        if text != self._last_error:  # once per kind: a log line is an event too
            self._last_error = text
            logger.warning("[events] a heartbeat beat failed, the next one still runs: %s", text)

    # ---- this copy --------------------------------------------------------------------------------------------------

    def _own_status(self) -> dict:
        """The status of the last beat; the first call before any beat reads it once so there is something to say.  Building an answer never samples again."""
        if self._status is None:
            self._status = self.source.status()
        return self._status

    def build(self) -> dict:
        """This copy's heartbeat now (the status is the one of the last beat)."""
        stats = getattr(self.bus, "stats", None)
        groups: list = []
        types: list = []
        totals = {"published": 0, "delivered": 0, "failed": 0}
        if stats is not None:
            t = stats.totals()
            totals = {"published": t["published"], "delivered": t["delivered"], "failed": t["failed"]}
            by_group: dict[str, dict] = {}
            for c in stats.all_subscribers():
                group = c.meta.get("group")
                if c.meta.get("kind") != "handler" or not group:
                    continue
                at = by_group.setdefault(group, {"group": group, "delivered": 0, "failed": 0, "retried": 0, "dead": 0})
                at["delivered"] += c.delivered
                at["failed"] += c.failed
                at["retried"] += c.retried
                at["dead"] += c.dead_lettered
            groups = list(by_group.values())[: HEARTBEAT_LIMITS["groups"]]
            ranked = sorted(((c.type, c.published) for c in stats.all_types()), key=lambda r: (-r[1], r[0]))
            types = [{"type": name, "published": published} for name, published in ranked[: HEARTBEAT_LIMITS["types"]] if published > 0]
        return {
            "instanceId": self.bus.instance_id,
            "role": self.source.role,
            "version": self.source.version,
            "startedAt": iso_ms(self._started_at),
            "host": self.host,
            "plugins": list(self.source.plugins())[: HEARTBEAT_LIMITS["plugins"]],
            "runs": {**self.source.runs(), "groups": self.bus.consumed_groups()[: HEARTBEAT_LIMITS["groups"]]},
            "health": list(self.source.failing())[: HEARTBEAT_LIMITS["health"]],
            "status": self._own_status(),
            "events": {**totals, "groups": groups, "types": types},
        }

    # ---- the other copies -------------------------------------------------------------------------------------------

    def _receive(self, event: CliEvent) -> None:
        """A heartbeat from the transport: dropped (and counted) when it is not valid."""
        try:
            size = len(json.dumps(event.data if event.data is not None else {}, separators=(",", ":"), ensure_ascii=False).encode("utf-8"))
        except (TypeError, ValueError):
            self._dropped += 1
            return
        check = validate_heartbeat(event.data, size)
        if not check["ok"]:
            self._dropped += 1
            return
        heartbeat = check["heartbeat"]
        copy_id = heartbeat["instanceId"]
        # This copy's own numbers are read live; another copy cannot claim this id
        if copy_id == self.bus.instance_id:
            return
        now = self._clock()
        self._expire(now)
        if copy_id not in self._seen and len(self._seen) >= MAX_COPIES:
            # Full: the stalest copy makes room, a new one is never refused (contract 32)
            del self._seen[min(self._seen, key=lambda i: self._seen[i].at)]
        self._seen[copy_id] = _Seen(heartbeat, now)

    def _expire(self, now: float) -> None:
        for copy_id in [i for i, s in self._seen.items() if now - s.at > COPY_TTL_SECONDS]:
            del self._seen[copy_id]

    def heartbeats(self, now: Optional[float] = None) -> list:
        """The heartbeats of the copies seen in the last 2 minutes, this copy's (built now) first."""
        self._expire(self._clock() if now is None else now)
        return [self.build(), *(s.heartbeat for s in self._seen.values())]

    def heartbeat_of(self, instance_id: str, now: Optional[float] = None) -> Optional[dict]:
        """One copy's heartbeat (``None`` when unknown)."""
        if instance_id == self.bus.instance_id:
            return self.build()
        self._expire(self._clock() if now is None else now)
        seen = self._seen.get(instance_id)
        return seen.heartbeat if seen else None

    def copies(self, now: Optional[float] = None) -> list:
        """The copies, this one first, then by start time."""
        now = self._clock() if now is None else now
        self._expire(now)

        def info(hb: dict, own: bool, at: float) -> dict:
            return {
                "instanceId": hb["instanceId"], "self": own, "role": hb["role"], "version": hb["version"], "startedAt": hb["startedAt"], "host": hb["host"],
                "heartbeatAge": 0 if own else max(0, math.floor((now - at) + 0.5)), "plugins": hb["plugins"], "runs": hb["runs"], "health": hb["health"],
                "status": hb["status"],
            }

        others = sorted((info(s.heartbeat, False, s.at) for s in self._seen.values()), key=lambda c: (c["startedAt"], c["instanceId"]))
        return [info(self.build(), True, now), *others]

    def consumers_of(self, group: str) -> int:
        """How many copies consume the group: this one by its own list, the others by their last heartbeat (no heartbeat is built)."""
        self._expire(self._clock())
        return (1 if group in self.bus.consumed_groups() else 0) + sum(1 for s in self._seen.values() if group in s.heartbeat["runs"]["groups"])

    @property
    def dropped_heartbeats(self) -> int:
        """Heartbeats dropped for being too large, malformed or over the cap of copies."""
        return self._dropped

    def problems(self) -> list:
        return self._tracker.current()

    # ---- one beat ---------------------------------------------------------------------------------------------------

    async def tick(self) -> None:
        """One beat: sends the heartbeat (not on the memory transport: one copy) and looks at the set.  Beats never overlap: a call waits for the one
        running."""
        if self._lock is None:
            self._lock = asyncio.Lock()
        async with self._lock:
            self._status = self.source.status()  # the only place the CPU is sampled: once per beat
            if getattr(self.bus, "transport_name", "memory") != "memory":
                try:
                    # A heartbeat is internal data: never an error of the caller when the transport is away
                    await self.bus.publish(HEARTBEAT_EVENT, self.build())
                except asyncio.CancelledError:
                    raise
                except Exception:  # noqa: BLE001
                    pass
            await self._look()

    async def _look(self) -> None:
        now = self._clock()
        backlog: list = []
        transport_down = False
        try:
            stats = await self.bus.transport_stats()
            backlog = [g.group for g in stats.groups if g.pending > 0 and not g.group.startswith("instance.")]
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            transport_down = True
        problems = self._tracker.observe(
            now * 1000, self._started_at, transport_down or bool(self.source.events_failing()), self.heartbeats(now), backlog,
        )
        keys = {p["key"] for p in problems}
        report = self.source.report
        if report is not None:
            for p in problems:
                report(p["key"], p["title"], True, p["detail"])
            for key in self._reported_keys - keys:
                report(key, key, False, None)
        self._reported_keys = keys
