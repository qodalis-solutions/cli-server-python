"""Events over a database (contract section 5): the events, the groups and one delivery per event and group live in ``QdEvents``, ``QdEventGroups``
and ``QdEventDeliveries`` (migration source ``qd-events``).  Copies broadcast to each other through one instance group each; a group's handler runs in
one copy per event, retried at the contract's delays and dead-lettered after ``max_attempts``.  Times are ISO 8601 UTC text, documents JSON text."""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Optional

from qodalis_server_databases import CodeSource, QdMigration, code_source, column_exists, quote_ident, quote_table, table_exists
from qodalis_server_databases.scheduled_events import DatabaseScheduledEventStore, create_scheduled_events_table
from qodalis_server_databases.connection import QdSqlConnection, QdSqlSession
from qodalis_server_databases.config_store import SQL_DIALECT_TITLES
from qodalis_server_databases.dialects import TRANSACTION
from qodalis_server_databases.runner import QdMigrationDatabaseOptions, QdMigrationRunner, QdMigrationRunOptions
from qodalis_server_abstractions import QdTableNameOptions, qd_table_name
from qodalis_server_abstractions.events import (
    DEFAULT_EVENT_ATTEMPTS,
    DEFAULT_EVENT_PARALLEL,
    EVENT_HANDLER_TIMEOUT_MS,
    QdEvent,
    QdEventAudience,
    QdEventDeadLetter,
    QdEventGroup,
    QdEventGroupDeclaration,
    QdEventGroupStats,
    QdEventTransportHost,
    QdEventTransportStats,
    EventTokenBucket,
    qd_event_pattern_matches,
    event_retry_delay,
)

from .db_errors import is_deadlock, is_unique_violation

__all__ = ["DatabaseEventTransport", "EVENTS_MIGRATION_SOURCE", "EVENTS_TABLES", "events_migrations", "table_names"]

logger = logging.getLogger("qodalis_server_events_database")

#: The migration source of the events tables.
EVENTS_MIGRATION_SOURCE = "qd-events"
#: Base names of the tables; the full name is the prefix (default ``Qd``) + ``Events``, ``EventGroups``, ``EventDeliveries``.
EVENTS_TABLES = ("Events", "EventGroups", "EventDeliveries")

_TYPES = {
    "postgres": {"key": "varchar(64)", "short": "varchar(200)", "long": "text", "time": "varchar(30)", "int": "integer"},
    "mysql": {"key": "varchar(64)", "short": "varchar(200)", "long": "longtext", "time": "varchar(30)", "int": "int"},
    "mssql": {"key": "nvarchar(64)", "short": "nvarchar(200)", "long": "nvarchar(max)", "time": "varchar(30)", "int": "int"},
    "sqlite": {"key": "TEXT", "short": "TEXT", "long": "TEXT", "time": "TEXT", "int": "INTEGER"},
}

MAX_ERROR_CHARS = 2000
CLAIM_MAX = 200
IN_CHUNK = 400
RETENTION_BATCH = 1000
HOUR_MS = 3_600_000
DELIVERED_AT_EVERY_MS = 5_000
DONE_WINDOW_MS = 10
DONE_BATCH = 200
WAKE_FREE_SLOTS = 5
INSTANCE_PREFIX = "instance."


def table_names(table_prefix: Optional[str] = None, schema: Optional[str] = None, tables: Optional[dict[str, str]] = None) -> dict[str, str]:
    options = QdTableNameOptions(table_prefix=table_prefix, tables=dict(tables or {}), schema=schema)
    return {base: qd_table_name(base, options) for base in EVENTS_TABLES}


def events_migrations(names: dict[str, str], schema: Optional[str] = None, table_prefix: Optional[str] = None, tables: Optional[dict] = None) -> CodeSource:
    """The events tables as migrations (source ``qd-events``): ``1`` the tables, ``2`` the pause of a group, ``3`` the scheduled events table and the time an
    event was asked for, ``4`` the declaration of a group."""

    async def up(db: QdSqlSession) -> None:
        d = db.dialect
        t = _TYPES[d]

        def q(name: str) -> str:
            return quote_ident(d, name)

        def qt(base: str) -> str:
            return quote_table(d, names[base], schema)

        def col(name: str, kind: str, null: bool = False) -> str:
            return f"{q(name)} {kind} {'NULL' if null else 'NOT NULL'}"

        async def create(base: str, columns: list[str], primary_key: list[str], indexes: Optional[list[str]] = None) -> None:
            table = names[base]
            if await table_exists(db, table, schema):
                return
            pk_columns = ", ".join(q(c) for c in primary_key)
            pk_name = q(f"PK_{table}")
            definitions = ", ".join([*columns, f"CONSTRAINT {pk_name} PRIMARY KEY ({pk_columns})"])
            await db.exec(f"CREATE TABLE {qt(base)} ({definitions})")
            for statement in indexes or []:
                await db.exec(statement)

        await create(
            "Events",
            [col("Id", t["short"]), col("Type", t["short"]), col("Source", t["short"]), col("Timestamp", t["time"]), col("DataJson", t["long"]), col("AudienceJson", t["long"]),
             col("CorrelationId", t["short"], True), col("CausationId", t["short"], True), col("Hops", t["int"]), col("CreatedAt", t["time"])],
            ["Id"], [f"CREATE INDEX {q('IX_' + names['Events'] + '_CreatedAt')} ON {qt('Events')} ({q('CreatedAt')})"],
        )
        await create(
            "EventGroups",
            [col("Name", t["short"]), col("Pattern", t["short"]), col("Source", t["short"]), col("Kind", t["key"]), col("MaxAttempts", t["int"]), col("SeenAt", t["time"]), col("DeliveredAt", t["time"], True)],
            ["Name"],
        )
        await create(
            "EventDeliveries",
            [col("Id", t["key"]), col("EventId", t["short"]), col("GroupName", t["short"]), col("Status", t["key"]), col("Attempts", t["int"]), col("AvailableAt", t["time"]),
             col("ClaimToken", t["key"], True), col("LeaseUntil", t["time"], True), col("Error", t["long"], True), col("FailedAt", t["time"], True)],
            ["Id"],
            [f"CREATE UNIQUE INDEX {q('UX_' + names['EventDeliveries'] + '_Event_Group')} ON {qt('EventDeliveries')} ({q('EventId')}, {q('GroupName')})",
             f"CREATE INDEX {q('IX_' + names['EventDeliveries'] + '_Group_Status_Available')} ON {qt('EventDeliveries')} ({q('GroupName')}, {q('Status')}, {q('AvailableAt')})"],
        )

    async def down(db: QdSqlSession) -> None:
        for base in ("EventDeliveries", "EventGroups", "Events"):
            await db.exec(f"DROP TABLE IF EXISTS {quote_table(db.dialect, names[base], schema)}")

    def add_column(d: str, table: str, column: str, kind: str, default: str = "") -> str:
        return f"ALTER TABLE {quote_table(d, table, schema)} {'ADD' if d == 'mssql' else 'ADD COLUMN'} {quote_ident(d, column)} {kind}{default}"

    async def up2(db: QdSqlSession) -> None:
        # The pause of a group (contract 28.2): read by every copy with its poll
        if not await column_exists(db, names["EventGroups"], "State", schema):
            await db.exec(add_column(db.dialect, names["EventGroups"], "State", f"{_TYPES[db.dialect]['key']} NOT NULL", " DEFAULT 'running'"))

    async def up3(db: QdSqlSession) -> None:
        # When a delayed event was asked for, kept on the released event (contract 28.1)
        if not await column_exists(db, names["Events"], "RequestedAt", schema):
            await db.exec(add_column(db.dialect, names["Events"], "RequestedAt", f"{_TYPES[db.dialect]['time']} NULL"))
        await create_scheduled_events_table(db, table_prefix, schema, tables)

    async def up4(db: QdSqlSession) -> None:
        # What the group's subscriber declared (system, purge, pauseEffect, title), kept with the group so every copy lists it the same way (contract 30)
        if not await column_exists(db, names["EventGroups"], "DeclarationJson", schema):
            await db.exec(add_column(db.dialect, names["EventGroups"], "DeclarationJson", f"{_TYPES[db.dialect]['long']} NULL"))

    async def nothing(db: QdSqlSession) -> None:
        return None

    async def upgrade_sources(db: QdSqlSession) -> None:
        # The ``source`` of stored events and groups (``qcli/…``, the official package names) decides who may claim ``system``
        from qodalis_server_databases import rewrite_stored_sources

        for base in ("Events", "EventGroups"):
            await rewrite_stored_sources(db, names[base], "Source", schema)

    return code_source(EVENTS_MIGRATION_SOURCE, [
        QdMigration(id="1", name="events tables", up=up, down=down),
        QdMigration(id="2", name="group state (pause)", up=up2, down=nothing),
        QdMigration(id="3", name="scheduled events and the time an event was asked for", up=up3, down=nothing),
        QdMigration(id="4", name="group declaration", up=up4, down=nothing),
    ]).owning(names.values(), upgrade_sources)


def _chunks(items: list, size: int) -> list[list]:
    return [items[i:i + size] for i in range(0, len(items), size)]


def _marks(n: int) -> str:
    return ", ".join("?" for _ in range(n))


def _paging(dialect: str, size: int, skip: int = 0) -> tuple[str, list[int]]:
    if dialect == "mssql":
        return " OFFSET ? ROWS FETCH NEXT ? ROWS ONLY", [skip, size]
    return " LIMIT ? OFFSET ?", [size, skip]


@dataclass
class _GroupRow:
    name: str
    pattern: str
    source: str
    kind: str
    max_attempts: int
    seen_at: str
    declaration: Optional[QdEventGroupDeclaration] = None


@dataclass(eq=False)
class _Local:
    name: str
    instance: bool
    group: Optional[QdEventGroup] = None
    running: int = 0
    last_delivered_at: Optional[str] = None
    delivered_written_at: float = 0.0
    #: ``rate_per_second``: a claim takes only as many deliveries as there are whole tokens (contract 28.2).
    bucket: Optional[EventTokenBucket] = None
    #: The group's ``State`` column as this copy last read it (its own pause or resume sets it at once).
    paused: bool = False
    #: False until the ``State`` column was read once: a group is never delivered to before that, so a paused group stays paused after a restart (contract 30).
    state_known: bool = False


@dataclass
class _Claimed:
    delivery_id: str
    token: str
    attempts: int
    event: QdEvent


class DatabaseEventTransport:
    """``IQdEventTransport`` over the databases plugin's connection."""

    name = "database"
    durable = True

    def describe(self) -> str:
        """What the health entry ``events`` shows as the transport in use: ``database (PostgreSQL)``."""
        return f"database ({SQL_DIALECT_TITLES.get(self.connection.dialect, self.connection.dialect)})"

    def __init__(self, connection: QdSqlConnection, *, table_prefix: Optional[str] = None, schema: Optional[str] = None, tables: Optional[dict[str, str]] = None,
                 history: Optional[dict[str, Any]] = None, poll_ms: float = 1000, retention_hours: float = 72, batch_window_ms: float = 0, batch_max: int = 100,
                 group_cache_ms: float = 5000, lease_ms: float = 120_000, handler_timeout_ms: float = EVENT_HANDLER_TIMEOUT_MS, refresh_ms: float = 20_000,
                 instance_ttl_ms: float = 120_000, group_ttl_ms: float = 7 * 24 * HOUR_MS, stop_wait_ms: float = 10_000,
                 clock: Optional[Callable[[], datetime]] = None, retry_delay: Optional[Callable[[int], float]] = None,
                 monotonic: Optional[Callable[[], float]] = None) -> None:
        self.connection = connection
        self.schema = schema
        self.names = table_names(table_prefix, schema, tables)
        self.migration_source = events_migrations(self.names, schema, table_prefix, tables)
        #: Seconds on a clock that never goes back: the token bucket's time (tests move it).
        self._monotonic = monotonic or time.monotonic
        self._history = history or {"table_prefix": table_prefix, "schema": schema}
        self.poll_ms, self.retention_hours, self.batch_window_ms, self.batch_max = poll_ms, retention_hours, batch_window_ms, batch_max
        self.group_cache_ms, self.lease_ms, self.handler_timeout_ms, self.refresh_ms = group_cache_ms, lease_ms, handler_timeout_ms, refresh_ms
        self.instance_ttl_ms, self.group_ttl_ms, self.stop_wait_ms = instance_ttl_ms, group_ttl_ms, stop_wait_ms
        self._clock = clock
        self._retry_delay = retry_delay or event_retry_delay
        self._host: Optional[QdEventTransportHost] = None
        self._started = False
        self._stopped = False
        self._registered = False
        self._instance_name = ""
        self._local: dict[str, _Local] = {}
        self._running: set = set()
        self._warned: set[str] = set()
        self._wake_names: set[str] = set()
        self._wake = asyncio.Event() if False else None  # created in start (needs the loop)
        self._poll_task: Optional[asyncio.Task] = None
        self._refresh_task: Optional[asyncio.Task] = None
        self._next_retention_at = 0.0
        self._cache: Optional[tuple[float, list[_GroupRow]]] = None
        self._group_hits = 0
        self._group_misses = 0
        self._queue: list[tuple[list[QdEvent], "asyncio.Future[None]"]] = []
        self._queued = 0
        self._flush_handle: Optional[asyncio.TimerHandle] = None
        self._flush_delay = 0.0
        self._flush_lock: Optional[asyncio.Lock] = None
        self._tick_lock: Optional[asyncio.Lock] = None
        self._failing = False
        self._done: list[tuple[str, _Local, "asyncio.Future[None]"]] = []
        self._done_handle: Optional[asyncio.TimerHandle] = None
        self._ready_lock: Optional[asyncio.Lock] = None
        self._is_ready = False
        self._tasks: set = set()
        #: Groups this copy registered without consuming (the row is kept, no poll takes them).
        self._register_only: dict[str, QdEventGroup] = {}
        #: The delayed events of this database (contract 28.1): the bus keeps them here and releases them when due.
        self.scheduled_events = DatabaseScheduledEventStore(connection, table_prefix, schema, tables, self.ready, (lambda: self._now()) if clock else None)

    # -- plumbing -----------------------------------------------------------------------------------------------------------

    def _now(self) -> datetime:
        return self._clock() if self._clock else datetime.now(timezone.utc)

    def _iso(self, offset_ms: float = 0) -> str:
        return (self._now() + timedelta(milliseconds=offset_ms)).astimezone(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")

    async def ready(self) -> None:
        """Creates the tables (the migration source ``qd-events``); runs once."""
        if self._is_ready:
            return
        if self._ready_lock is None:
            self._ready_lock = asyncio.Lock()
        async with self._ready_lock:
            if self._is_ready:
                return
            runner = QdMigrationRunner("events", QdMigrationDatabaseOptions(self.connection, table_prefix=self._history.get("table_prefix"), schema=self._history.get("schema"), tables=self._history.get("tables")))
            runner.add_source(self.migration_source)
            run = await runner.up(QdMigrationRunOptions(trigger="startup", wait=True))
            if getattr(run, "status", None) == "failed":
                raise RuntimeError(f"events schema: {getattr(run, 'error', '')}")
            self._is_ready = True

    async def _session(self, fn: Callable[..., Any]) -> Any:
        await self.ready()
        async with self.connection.session() as db:
            d = db.dialect
            return await fn(db, lambda b: quote_table(d, self.names[b], self.schema), lambda n: quote_ident(d, n))

    async def _tx(self, fn: Callable[..., Any]) -> Any:
        async def inner(db: QdSqlSession, t: Callable, q: Callable) -> Any:
            tx = TRANSACTION[db.dialect]
            await db.exec(tx["begin"])
            try:
                result = await fn(db, t, q)
                await db.exec(tx["commit"])
                return result
            except BaseException:
                try:
                    await db.exec(tx["rollback"])
                except Exception:  # noqa: BLE001 - the original error wins
                    pass
                raise

        return await self._session(inner)

    def _spawn(self, coroutine: Any) -> "asyncio.Task":
        task = asyncio.get_running_loop().create_task(coroutine)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    def _healthy(self, ok: bool, message: Optional[str] = None) -> None:
        if ok and self._failing:
            self._failing = False
            if self._host:
                self._host.health_ok()
        elif not ok and not self._failing:
            self._failing = True
            if self._host:
                self._host.health_failing(message or "the events database failed")

    def _warn_once(self, key: str, message: str) -> None:
        if key in self._warned:
            return
        self._warned.add(key)
        if self._host:
            self._host.log_warn(message)

    # -- start and stop -----------------------------------------------------------------------------------------------------

    async def start(self, host: QdEventTransportHost) -> None:
        self._host = host
        self._stopped = False
        self._started = True
        self._wake = asyncio.Event()
        self._flush_lock, self._tick_lock = asyncio.Lock(), asyncio.Lock()
        self._instance_name = f"{INSTANCE_PREFIX}{host.instance_id}"
        self._local[self._instance_name] = _Local(self._instance_name, True, state_known=True)
        try:
            await self._register()
            host.health_ok()
        except Exception as err:  # noqa: BLE001
            # The database may be down for a moment: the refresh loop registers again; publishes reject meanwhile
            self._healthy(False, f"events database: {err}")
            host.log_warn(f"the events database is not ready; trying again: {err}")
        self._refresh_task = self._spawn(self._refresh_loop())
        self._poll_task = self._spawn(self._poll_loop())

    async def stop(self) -> None:
        self._stopped = True
        self._started = False
        for task in (self._poll_task, self._refresh_task):
            if task:
                task.cancel()
        if self._flush_handle:
            self._flush_handle.cancel()
            self._flush_handle = None
        # What finished is deleted at once (handlers waiting for it end now), so it is not delivered again; then the running handlers get their time
        if self._done:
            self._flush_done(0)
        if self._running:
            await asyncio.wait(list(self._running), timeout=self.stop_wait_ms / 1000)
        while self._done:
            await self._delete_done()
        if self._done_handle:
            self._done_handle.cancel()
            self._done_handle = None
        for task in list(self._tasks):
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        # This copy leaves: the others write no more deliveries for it
        if self._registered:
            try:
                async def leave(db: QdSqlSession, t: Callable, q: Callable) -> None:
                    await db.query(f"DELETE FROM {t('EventDeliveries')} WHERE {q('GroupName')} = ?", [self._instance_name])
                    await db.query(f"DELETE FROM {t('EventGroups')} WHERE {q('Name')} = ?", [self._instance_name])

                await self._session(leave)
            except Exception:  # noqa: BLE001
                pass
            self._registered = False
        # What was still waiting to be written is refused: the publisher keeps its event
        self._queued = 0
        for _events, future in self._queue:
            if not future.done():
                future.set_exception(RuntimeError("the events database transport is stopped"))
        self._queue.clear()
        for _events, future in self._queue:
            if not future.done():
                future.set_exception(RuntimeError("the events database transport stopped"))
        self._queue.clear()
        self._queued = 0

    async def _refresh_loop(self) -> None:
        while True:
            await asyncio.sleep(self.refresh_ms / 1000)
            try:
                await self.maintain()
            except Exception:  # noqa: BLE001
                pass

    async def _poll_loop(self) -> None:
        assert self._wake is not None
        delay = self.poll_ms / 1000
        loop = asyncio.get_running_loop()
        last_full = loop.time()
        while True:
            # The full pass has its own timer (contract 23): a copy busy with its own publishes (each one a wake) still takes other copies' broadcasts,
            # retries and lease expiries every ``poll_ms``
            remaining = max(0.0, last_full + delay - loop.time())
            try:
                await asyncio.wait_for(self._wake.wait(), timeout=remaining)
                self._wake.clear()
                everything = loop.time() - last_full >= delay
            except asyncio.TimeoutError:
                everything = True
            if everything:
                last_full = loop.time()
            await self._tick(everything)

    async def _register(self) -> None:
        """Writes this copy's instance group and the groups it subscribed."""
        await self._upsert_group(_GroupRow(self._instance_name, "*", "core", "instance", 1, ""))
        for local in list(self._local.values()):
            if local.group:
                await self._upsert_group(_GroupRow(local.name, local.group.pattern, local.group.source, "group", local.group.max_attempts, "", local.group.declaration))
        for group in list(self._register_only.values()):
            await self._upsert_group(_GroupRow(group.name, group.pattern, group.source, "group", group.max_attempts, "", group.declaration))
        self._registered = True
        self._cache = None

    async def _upsert_group(self, row: _GroupRow) -> None:
        seen_at = self._iso()
        for attempt in range(3):
            async def look(db: QdSqlSession, t: Callable, q: Callable) -> list:
                return await db.query(f"SELECT {q('Pattern')}, {q('SeenAt')} FROM {t('EventGroups')} WHERE {q('Name')} = ?", [row.name])

            existing = await self._session(look)
            try:
                if not existing:
                    async def insert(db: QdSqlSession, t: Callable, q: Callable) -> None:
                        await db.query(f"INSERT INTO {t('EventGroups')} ({q('Name')}, {q('Pattern')}, {q('Source')}, {q('Kind')}, {q('MaxAttempts')}, {q('SeenAt')}, {q('DeclarationJson')}) VALUES (?, ?, ?, ?, ?, ?, ?)",
                                       [row.name, row.pattern, row.source, row.kind, row.max_attempts, seen_at,
                                        json.dumps(row.declaration.to_dict(), separators=(",", ":")) if row.declaration else None])

                    await self._session(insert)
                    return
                stored = str(existing[0]["Pattern"])
                live = str(existing[0]["SeenAt"]) > self._iso(-self.instance_ttl_ms)
                if stored != row.pattern and live:
                    # A configuration error: the row keeps the pattern of the copy that wrote it; each copy keeps what it asked for
                    self._warn_once(f"pattern:{row.name}", f"the event group {row.name} is subscribed with the pattern {row.pattern} here and {stored} by another copy")

                    async def touch(db: QdSqlSession, t: Callable, q: Callable) -> None:
                        await db.query(f"UPDATE {t('EventGroups')} SET {q('SeenAt')} = ? WHERE {q('Name')} = ?", [seen_at, row.name])

                    await self._session(touch)
                else:
                    async def update(db: QdSqlSession, t: Callable, q: Callable) -> None:
                        declared = f", {q('DeclarationJson')} = ?" if row.declaration else ""
                        await db.query(f"UPDATE {t('EventGroups')} SET {q('Pattern')} = ?, {q('Source')} = ?, {q('MaxAttempts')} = ?, {q('SeenAt')} = ?{declared} WHERE {q('Name')} = ?",
                                       [row.pattern, row.source, row.max_attempts, seen_at,
                                        *([json.dumps(row.declaration.to_dict(), separators=(",", ":"))] if row.declaration else []), row.name])

                    await self._session(update)
                return
            except Exception as err:  # noqa: BLE001
                # Another copy inserted the same group at the same moment: look again
                if not is_unique_violation(err) or attempt == 2:
                    raise

    async def add_group(self, group: QdEventGroup) -> None:
        known = self._local.get(group.name)
        # Registered without consuming (contract 28.2): the row says the group exists, no poll of this copy takes its deliveries
        if group.consume is False:
            self._register_only[group.name] = group
            if not self._started or not self._registered:
                return
            await self._upsert_group(_GroupRow(group.name, group.pattern, group.source, "group", group.max_attempts, "", group.declaration))
            self._cache = None
            return
        self._register_only.pop(group.name, None)
        bucket = None
        if group.rate_per_second:
            bucket = known.bucket if known and known.bucket and known.bucket.rate_per_second == group.rate_per_second else EventTokenBucket(group.rate_per_second, self._monotonic() * 1000)
        self._local[group.name] = _Local(
            group.name, False, group, known.running if known else 0, known.last_delivered_at if known else None, known.delivered_written_at if known else 0.0,
            bucket=bucket, paused=known.paused if known else False, state_known=known.state_known if known else False,
        )
        if not self._started or not self._registered:
            return
        await self._upsert_group(_GroupRow(group.name, group.pattern, group.source, "group", group.max_attempts, "", group.declaration))
        self._cache = None
        self._wake_groups([group.name])

    async def remove_group(self, name: str) -> None:
        # This copy stops consuming; the group row and its deliveries stay for the other copies, or for this one after a restart
        self._local.pop(name, None)

    # -- publish ------------------------------------------------------------------------------------------------------------

    async def publish(self, events: list) -> None:
        if not events:
            return
        # A publish that was not stored fails (contract 22): the outbox keeps its row and tries again
        if self._stopped:
            raise RuntimeError("the events database transport is stopped")
        future: "asyncio.Future[None]" = asyncio.get_running_loop().create_future()
        self._queue.append((list(events), future))
        self._queued += len(events)
        self._flush_soon(0 if self._queued >= self.batch_max else self.batch_window_ms)
        await future

    def _flush_soon(self, delay_ms: float) -> None:
        loop = asyncio.get_running_loop()
        if self._flush_handle is not None:
            # A timer is set already: a longer wait keeps it, an immediate flush (a full batch) replaces it
            if delay_ms > 0 or self._flush_delay == 0:
                return
            self._flush_handle.cancel()
        self._flush_delay = delay_ms

        def fire() -> None:
            self._flush_handle = None
            self._spawn(self._flush())

        self._flush_handle = loop.call_later(delay_ms / 1000, fire)

    async def _flush(self) -> None:
        """One transaction for what was queued (at most ``batch_max`` events; the rest goes in the next)."""
        assert self._flush_lock is not None or True
        if self._flush_lock is None:
            self._flush_lock = asyncio.Lock()
        async with self._flush_lock:
            if not self._queue:
                return
            take: list = []
            count = 0
            while self._queue and (not take or count + len(self._queue[0][0]) <= self.batch_max):
                nxt = self._queue.pop(0)
                take.append(nxt)
                count += len(nxt[0])
            self._queued -= count
            if self._queue:
                self._flush_soon(0)
            try:
                woken = await self._write_batch([e for events, _ in take for e in events])
                self._healthy(True)
                for _, future in take:
                    if not future.done():
                        future.set_result(None)
                self._wake_groups(woken)
            except asyncio.CancelledError:
                # A writer that is cancelled fails its waiting publishers (contract 22): they keep their events and try again
                for _, future in take:
                    if not future.done():
                        future.set_exception(RuntimeError("the events database transport is stopped"))
                raise
            except Exception as err:  # noqa: BLE001
                await self._flush_one_by_one(take, err)

    async def _flush_one_by_one(self, take: list, err: BaseException) -> None:
        # One bad event must not cost the others their delivery (contract 21.3): the events are written one by one and only those that fail are refused
        if len(take) == 1 and len(take[0][0]) == 1:
            self._healthy(False, f"events database: {err}")
            if not take[0][1].done():
                take[0][1].set_exception(err)
            return
        wrote, last = False, err
        woken: list[str] = []
        for events, future in take:
            failures: list[BaseException] = []
            for event in events:
                try:
                    woken.extend(await self._write_batch([event]))
                    wrote = True
                except Exception as one:  # noqa: BLE001
                    failures.append(one)
                    last = one
            if not future.done():
                if failures:
                    future.set_exception(failures[0])
                else:
                    future.set_result(None)
        if wrote:
            self._healthy(True)
            self._wake_groups(woken)
        else:
            self._healthy(False, f"events database: {last}")

    def group_row_stats(self) -> dict:
        """What the group rows kept for ``group_cache_ms`` hold and how often a read used them: plain counters, for the plugin to show on the Cache tab (contract 35.4)."""
        return {"entries": len(self._cache[1]) if self._cache else 0, "hits": self._group_hits, "misses": self._group_misses}

    async def _group_rows(self) -> list[_GroupRow]:
        now = asyncio.get_running_loop().time() * 1000
        if self._cache and now - self._cache[0] < self.group_cache_ms:
            self._group_hits += 1
            return self._cache[1]
        self._group_misses += 1

        async def read(db: QdSqlSession, t: Callable, q: Callable) -> list:
            return await db.query(f"SELECT {q('Name')}, {q('Pattern')}, {q('Source')}, {q('Kind')}, {q('MaxAttempts')}, {q('SeenAt')} FROM {t('EventGroups')}")

        rows = await self._session(read)
        mapped = [_GroupRow(str(r["Name"]), str(r["Pattern"]), str(r["Source"]), "instance" if str(r["Kind"]) == "instance" else "group", int(r["MaxAttempts"] or 0) or DEFAULT_EVENT_ATTEMPTS, str(r["SeenAt"])) for r in rows]
        self._cache = (now, mapped)
        return mapped

    async def _write_batch(self, events: list[QdEvent]) -> list[str]:
        """Inserts the events and one delivery per matching group and per other live copy; an id that exists already is skipped.  Answers the local groups it woke."""
        groups = await self._group_rows()
        live_since = self._iso(-self.instance_ttl_ms)
        unique: dict[str, QdEvent] = {}
        for e in events:
            unique.setdefault(e.id, e)
        attempt = 0
        while True:
            try:
                async def work(db: QdSqlSession, t: Callable, q: Callable) -> list[str]:
                    ids = list(unique)
                    existing: set[str] = set()
                    for part in _chunks(ids, IN_CHUNK):
                        for r in await db.query(f"SELECT {q('Id')} FROM {t('Events')} WHERE {q('Id')} IN ({_marks(len(part))})", part):
                            existing.add(str(r["Id"]))
                    now = self._iso()
                    event_rows: list[list] = []
                    delivery_rows: list[list] = []
                    woken: set[str] = set()
                    for event in unique.values():
                        if event.id in existing:
                            continue
                        anyone = False
                        for g in groups:
                            take = qd_event_pattern_matches(event.type, g.pattern) if g.kind == "group" else (g.name != self._instance_name and g.seen_at >= live_since)
                            if not take:
                                continue
                            anyone = True
                            if g.kind == "group" and g.name in self._local:
                                woken.add(g.name)
                            delivery_rows.append([str(uuid.uuid4()), event.id, g.name, "pending", 0, now])
                        # An event nobody takes is not stored
                        if anyone:
                            event_rows.append([event.id, event.type, event.source, event.timestamp, json.dumps(event.data or {}, separators=(",", ":"), default=str),
                                               json.dumps(_audience_json(event.audience), separators=(",", ":")), event.correlation_id, event.causation_id, event.hops or 0, now,
                                               event.requested_at])

                    async def insert(table: str, columns: list[str], rows: list[list]) -> None:
                        for part in _chunks(rows, max(1, 1800 // len(columns))):
                            await db.query(f"INSERT INTO {t(table)} ({', '.join(q(c) for c in columns)}) VALUES {', '.join(f'({_marks(len(columns))})' for _ in part)}",
                                           [v for row in part for v in row])

                    await insert("Events", ["Id", "Type", "Source", "Timestamp", "DataJson", "AudienceJson", "CorrelationId", "CausationId", "Hops", "CreatedAt", "RequestedAt"], event_rows)
                    await insert("EventDeliveries", ["Id", "EventId", "GroupName", "Status", "Attempts", "AvailableAt"], delivery_rows)
                    return list(woken)

                return await self._tx(work)
            except Exception as err:  # noqa: BLE001
                # Another copy stored the same id meanwhile (publishing is idempotent by id), or a deadlock: look again
                if (is_unique_violation(err) or is_deadlock(err)) and attempt < 3:
                    attempt += 1
                    continue
                raise

    # -- consume ------------------------------------------------------------------------------------------------------------

    def _wake_groups(self, names: list[str]) -> None:
        """Looks for deliveries soon: the named groups (a publish or a finished delivery in this process)."""
        if not self._started or self._stopped or not names or self._wake is None:
            return
        self._wake_names.update(names)
        self._wake.set()

    async def _tick(self, everything: bool) -> None:
        """One pass at a time (the poll looks at every group of this copy, a wake only at the named ones)."""
        if self._tick_lock is None:
            self._tick_lock = asyncio.Lock()
        async with self._tick_lock:
            try:
                await self._pass(everything)
            except Exception:  # noqa: BLE001
                pass

    async def _pass(self, everything: bool) -> None:
        only = set(self._wake_names)
        self._wake_names.clear()
        if self._stopped or not self._started:
            return
        if not self._registered:
            try:
                await self._register()
                self._healthy(True)
            except Exception as err:  # noqa: BLE001
                self._healthy(False, f"events database: {err}")
                return
        if everything:
            await self._refresh_states()
        targets = [g for g in list(self._local.values()) if (everything or g.name in only) and (g.instance or g.group)]
        # A group whose state was never read (a new copy, a group just added) is read now, before anything is claimed for it
        unread = [g.name for g in targets if not g.instance and not g.state_known]
        if unread:
            await self._refresh_states(unread)
        for g in targets:
            # A paused group starts nothing new (a broadcast group is never paused)
            if g.paused and not g.instance:
                continue
            if not g.instance and not g.state_known:
                continue
            # A broadcast (an instance group) is never rationed: every pending one is taken at each poll, in pages, so a kick, a revocation or a cache drop
            # is not delayed behind a backlog or a stuck handler (contract 22).  A group is limited by ``parallel``; a batch group has one call at a time.
            while True:
                if g.instance:
                    capacity = CLAIM_MAX
                elif g.group and g.group.batch:
                    capacity = g.group.batch[0] if g.running == 0 else 0
                else:
                    capacity = min(CLAIM_MAX, self._parallel_of(g) - g.running)
                # A claim counts an attempt and leases the delivery: take only what can start now, or a low rate would let leases run out and dead-letter
                # deliveries that never ran (contract 28.2)
                if g.bucket is not None:
                    capacity = min(capacity, g.bucket.available(self._monotonic() * 1000))
                if capacity <= 0:
                    break
                try:
                    claimed = await self._claim(g, capacity)
                    self._healthy(True)
                except Exception as err:  # noqa: BLE001
                    self._healthy(False, f"events database: {err}")
                    if self._host:
                        self._host.log_warn(f"reading the deliveries of {g.name} failed: {err}")
                    break
                if g.bucket is not None:
                    g.bucket.take(len(claimed), self._monotonic() * 1000)
                # Paused between the claim and the start: the claim is given back, and it was not an attempt
                if claimed and g.paused and not g.instance:
                    # If the release fails the lease runs out and the claim counts as an attempt; the other groups of this pass are still served
                    try:
                        await self._release_claims(claimed)
                    except Exception as err:  # noqa: BLE001
                        if self._host:
                            self._host.log_warn(f"giving back the claimed deliveries of {g.name} failed; they are delivered when their lease runs out: {err}")
                    break
                if claimed and g.group and g.group.batch:
                    self._run_batch(g, claimed)
                else:
                    for c in claimed:
                        self._run(g, c)
                if not g.instance or len(claimed) < capacity:
                    break

    async def _claim(self, g: _Local, limit: int) -> list[_Claimed]:
        now = self._iso()
        token = str(uuid.uuid4())
        lease = self._iso(self.lease_ms)
        max_attempts = 2**62 if g.instance else g.group.max_attempts  # type: ignore[union-attr]

        async def work(db: QdSqlSession, t: Callable, q: Callable) -> list[_Claimed]:
            sql_page, page_params = _paging(db.dialect, limit)
            due = f"{q('Status')} = 'pending' AND {q('AvailableAt')} <= ? AND ({q('LeaseUntil')} IS NULL OR {q('LeaseUntil')} < ?)"
            candidates = await db.query(f"SELECT {q('Id')} FROM {t('EventDeliveries')} WHERE {q('GroupName')} = ? AND {due} ORDER BY {q('AvailableAt')}, {q('Id')}{sql_page}",
                                        [g.name, now, now, *page_params])
            if not candidates:
                return []
            ids = [str(r["Id"]) for r in candidates]
            # One conditional update: a delivery another copy took meanwhile no longer matches; the claim counts as an attempt
            await db.query(f"UPDATE {t('EventDeliveries')} SET {q('ClaimToken')} = ?, {q('LeaseUntil')} = ?, {q('Attempts')} = {q('Attempts')} + 1 WHERE {q('Id')} IN ({_marks(len(ids))}) AND {due}",
                           [token, lease, *ids, now, now])
            rows = await db.query(
                f"SELECT d.{q('Id')} AS {q('DeliveryId')}, d.{q('Attempts')}, e.{q('Id')} AS {q('EventId')}, e.{q('Type')}, e.{q('Source')}, e.{q('Timestamp')}, e.{q('DataJson')}, "
                f"e.{q('AudienceJson')}, e.{q('CorrelationId')}, e.{q('CausationId')}, e.{q('Hops')}, e.{q('RequestedAt')} FROM {t('EventDeliveries')} d INNER JOIN {t('Events')} e ON e.{q('Id')} = d.{q('EventId')} "
                f"WHERE d.{q('ClaimToken')} = ? AND d.{q('GroupName')} = ? ORDER BY d.{q('AvailableAt')}, d.{q('Id')}", [token, g.name])
            out: list[_Claimed] = []
            exhausted: list[_Claimed] = []
            for r in rows:
                claimed = _Claimed(str(r["DeliveryId"]), token, int(r["Attempts"] or 0), _event_of(r))
                (exhausted if claimed.attempts > max_attempts else out).append(claimed)
            # A delivery whose claim was cut short ``max_attempts`` times is dead: it is not run again
            for c in exhausted:
                await self._mark_dead(db, t, q, c, "the copy that delivered it stopped before it finished")
            return out

        return await self._session(work)

    async def _refresh_states(self, only: Optional[list] = None) -> None:
        """The group states of the table, for the groups this copy consumes: a pause or resume by any copy takes effect within a poll."""
        names = only if only is not None else [g.name for g in self._local.values() if not g.instance]
        if not names:
            return
        try:
            async def read(db: QdSqlSession, t: Callable, q: Callable) -> list:
                return await db.query(f"SELECT {q('Name')}, {q('State')} FROM {t('EventGroups')} WHERE {q('Name')} IN ({_marks(len(names))})", names)

            for r in await self._session(read):
                g = self._local.get(str(r["Name"]))
                if g is not None:
                    g.paused = str(r["State"]) == "paused"
                    g.state_known = True
        except Exception as err:  # noqa: BLE001
            self._healthy(False, f"events database: {err}")

    async def _release_claims(self, claimed: list) -> None:
        """Gives claimed deliveries back (``ClaimToken`` and lease cleared, ``Attempts`` as before the claim): none of them started."""
        async def work(db: QdSqlSession, t: Callable, q: Callable) -> None:
            for part in _chunks(claimed, IN_CHUNK):
                await db.query(
                    f"UPDATE {t('EventDeliveries')} SET {q('ClaimToken')} = NULL, {q('LeaseUntil')} = NULL, {q('Attempts')} = {q('Attempts')} - 1 "
                    f"WHERE {q('ClaimToken')} = ? AND {q('Id')} IN ({_marks(len(part))})", [part[0].token, *[c.delivery_id for c in part]])

        await self._session(work)

    async def purge_group(self, name: str) -> int:
        """Drops the group's pending deliveries that nobody holds (``pending`` and not under a live lease, which includes the ones waiting for a retry), in pages of
        1,000 so a large backlog does not lock the table.  The events stay for the other groups (and for retention); in flight and dead letters are not touched."""
        total = 0
        while True:
            async def work(db: QdSqlSession, t: Callable, q: Callable) -> int:
                sql_page, params = _paging(db.dialect, RETENTION_BATCH)
                now = self._iso()
                rows = await db.query(
                    f"SELECT {q('Id')} FROM {t('EventDeliveries')} WHERE {q('GroupName')} = ? AND {q('Status')} = 'pending' AND ({q('LeaseUntil')} IS NULL OR {q('LeaseUntil')} < ?) "
                    f"ORDER BY {q('AvailableAt')}, {q('Id')}{sql_page}", [name, now, *params])
                ids = [str(r["Id"]) for r in rows]
                # The lease condition again: a delivery another copy claimed since the select is in flight now and stays
                for part in _chunks(ids, IN_CHUNK):
                    await db.query(f"DELETE FROM {t('EventDeliveries')} WHERE {q('Status')} = 'pending' AND ({q('LeaseUntil')} IS NULL OR {q('LeaseUntil')} < ?) "
                                   f"AND {q('Id')} IN ({_marks(len(part))})", [now, *part])
                return len(ids)

            deleted = await self._session(work)
            total += deleted
            if deleted < RETENTION_BATCH:
                break
        return total

    async def set_group_state(self, name: str, state: str) -> dict:
        """Pauses or resumes a group (contract 28.2): the column is read by every copy with its poll, this copy applies it at once.  Survives a restart."""
        async def work(db: QdSqlSession, t: Callable, q: Callable) -> None:
            await db.query(f"UPDATE {t('EventGroups')} SET {q('State')} = ? WHERE {q('Name')} = ? AND {q('Kind')} = 'group'", [state, name])

        await self._session(work)
        local = self._local.get(name)
        if local is not None:
            local.paused = state == "paused"
            local.state_known = True
            if not local.paused:
                self._wake_groups([name])
        return {"durable": True}

    @staticmethod
    def _parallel_of(g: _Local) -> int:
        if g.group and g.group.batch:
            return 1
        return (g.group.parallel if g.group else None) or DEFAULT_EVENT_PARALLEL

    def _run(self, g: _Local, c: _Claimed) -> None:
        g.running += 1

        async def job() -> None:
            failure: Optional[BaseException] = None
            try:
                await self._handle(g, c)
            except asyncio.CancelledError:
                g.running -= 1
                raise
            except Exception as err:  # noqa: BLE001
                failure = err
            # The slot is free once the handler ended; the claim of more waits until a few slots are (fewer, larger claims)
            g.running -= 1
            parallel = self._parallel_of(g)
            if g.running == 0 or parallel - g.running >= min(WAKE_FREE_SLOTS, parallel):
                self._wake_groups([g.name])
            try:
                if failure is None:
                    await self._complete(g, c)
                else:
                    await self._fail(g, c, failure)
            except Exception as err:  # noqa: BLE001
                # The lease runs out and the delivery comes again
                if self._host:
                    self._host.log_warn(f"recording the delivery of {c.event.type} to {g.name} failed: {err}")

        task = self._spawn(job())
        self._running.add(task)
        task.add_done_callback(self._running.discard)

    def _run_batch(self, g: _Local, claimed: list[_Claimed]) -> None:
        """One call of a batch group's handler with everything claimed: it succeeds or fails as a whole."""
        g.running += 1

        async def job() -> None:
            failure: Optional[BaseException] = None
            try:
                await self._with_timeout(lambda: g.group.batch[1]([c.event for c in claimed]))  # type: ignore[union-attr,index]
            except asyncio.CancelledError:
                g.running -= 1
                raise
            except Exception as err:  # noqa: BLE001
                failure = err
            g.running -= 1
            self._wake_groups([g.name])
            try:
                await asyncio.gather(*[self._fail(g, c, failure) if failure is not None else self._complete(g, c) for c in claimed])
            except Exception as err:  # noqa: BLE001
                if self._host:
                    self._host.log_warn(f"recording the deliveries to {g.name} failed: {err}")

        task = self._spawn(job())
        self._running.add(task)
        task.add_done_callback(self._running.discard)

    async def _with_timeout(self, call: Callable[[], Any]) -> None:
        async def run() -> None:
            result = call()
            if inspect.isawaitable(result):
                await result

        try:
            await asyncio.wait_for(run(), timeout=self.handler_timeout_ms / 1000)
        except asyncio.TimeoutError:
            raise RuntimeError(f"the handler took more than {self.handler_timeout_ms / 1000:g} seconds") from None

    async def _handle(self, g: _Local, c: _Claimed) -> None:
        if g.instance:
            assert self._host is not None
            return await self._with_timeout(lambda: self._host.deliver_broadcast(c.event))
        # A group row keeps the pattern of the copy that wrote it first: this copy's own pattern decides what its handler gets
        if not qd_event_pattern_matches(c.event.type, g.group.pattern):  # type: ignore[union-attr]
            return
        await self._with_timeout(lambda: g.group.handler(c.event))  # type: ignore[union-attr]

    def _observe(self, group: str, outcome: str, event: QdEvent, error: Optional[str] = None) -> None:
        """Tells the bus what happened to a delivery (the event stats, contract 27.1); never waits and never fails a delivery."""
        observe = self._host.observe if self._host else None
        if observe is None:
            return
        try:
            observe(group, outcome, event, error)
        except Exception:  # noqa: BLE001
            pass

    async def _complete(self, g: _Local, c: _Claimed) -> None:
        """A delivery that was handled is deleted: with the others that finished within a few milliseconds, in one statement."""
        if not g.instance:
            g.last_delivered_at = self._iso()
            self._observe(g.name, "delivered", c.event)
        future: "asyncio.Future[None]" = asyncio.get_running_loop().create_future()
        self._done.append((c.delivery_id, g, future))
        self._flush_done(0 if len(self._done) >= DONE_BATCH else DONE_WINDOW_MS)
        await future

    def _flush_done(self, delay_ms: float) -> None:
        if self._done_handle is not None:
            if delay_ms > 0:
                return
            self._done_handle.cancel()

        def fire() -> None:
            self._done_handle = None
            self._spawn(self._delete_done())

        self._done_handle = asyncio.get_running_loop().call_later(delay_ms / 1000, fire)

    async def _delete_done(self) -> None:
        batch = self._done[:DONE_BATCH]
        del self._done[:DONE_BATCH]
        if not batch:
            return
        if self._done:
            self._flush_done(0)
        try:
            async def work(db: QdSqlSession, t: Callable, q: Callable) -> None:
                for part in _chunks([d[0] for d in batch], IN_CHUNK):
                    await db.query(f"DELETE FROM {t('EventDeliveries')} WHERE {q('Id')} IN ({_marks(len(part))})", part)
                # The group's last delivery time, written at most every few seconds (it is for the stats, not the hot path)
                now_ms = asyncio.get_running_loop().time() * 1000
                for g in {d[1] for d in batch}:
                    if g.instance or not g.last_delivered_at or now_ms - g.delivered_written_at < DELIVERED_AT_EVERY_MS:
                        continue
                    g.delivered_written_at = now_ms
                    try:
                        await db.query(f"UPDATE {t('EventGroups')} SET {q('DeliveredAt')} = ? WHERE {q('Name')} = ?", [g.last_delivered_at, g.name])
                    except Exception:  # noqa: BLE001
                        pass

            await self._session(work)
            for _, _, future in batch:
                if not future.done():
                    future.set_result(None)
        except Exception as err:  # noqa: BLE001
            for _, _, future in batch:
                if not future.done():
                    future.set_exception(err)

    async def _fail(self, g: _Local, c: _Claimed, err: BaseException) -> None:
        message = (str(err) or err.__class__.__name__)[:MAX_ERROR_CHARS]
        if g.instance:
            # Broadcast: one attempt, no dead letters
            if self._host:
                self._host.log_warn(f"a broadcast subscriber failed for {c.event.type}: {message}")
            await self._complete(g, c)
            return
        self._observe(g.name, "failed", c.event, message)
        self._observe(g.name, "dead" if c.attempts >= g.group.max_attempts else "retried", c.event)  # type: ignore[union-attr]

        async def work(db: QdSqlSession, t: Callable, q: Callable) -> None:
            if c.attempts >= g.group.max_attempts:  # type: ignore[union-attr]
                await self._mark_dead(db, t, q, c, message)
                if self._host:
                    self._host.log_error(f"event {c.event.type} ({c.event.id}) is a dead letter of {g.name}: {message}")
            else:
                retry = self._retry_delay(c.attempts)
                await db.query(f"UPDATE {t('EventDeliveries')} SET {q('AvailableAt')} = ?, {q('Error')} = ?, {q('ClaimToken')} = NULL, {q('LeaseUntil')} = NULL "
                               f"WHERE {q('Id')} = ? AND {q('ClaimToken')} = ?", [self._iso(retry), message, c.delivery_id, c.token])

        await self._session(work)

    async def _mark_dead(self, db: QdSqlSession, t: Callable, q: Callable, c: _Claimed, message: str) -> None:
        await db.query(f"UPDATE {t('EventDeliveries')} SET {q('Status')} = 'dead', {q('Error')} = ?, {q('FailedAt')} = ?, {q('ClaimToken')} = NULL, {q('LeaseUntil')} = NULL "
                       f"WHERE {q('Id')} = ? AND {q('ClaimToken')} = ?", [message, self._iso(), c.delivery_id, c.token])

    async def idle(self) -> None:
        while self._running:
            await asyncio.gather(*list(self._running), return_exceptions=True)

    # -- maintenance --------------------------------------------------------------------------------------------------------

    async def maintain(self, retention: bool = False) -> None:
        """The copy shows it is alive, dead copies' instance groups go, and (hourly) old events and forgotten groups are deleted."""
        if not self._started or self._stopped:
            return
        names = [g.name for g in self._local.values()] + list(self._register_only)
        try:
            if not self._registered:
                await self._register()
            elif names:
                async def touch(db: QdSqlSession, t: Callable, q: Callable) -> list:
                    await db.query(f"UPDATE {t('EventGroups')} SET {q('SeenAt')} = ? WHERE {q('Name')} IN ({_marks(len(names))})", [self._iso(), *names])
                    # Another copy removes the instance group of a copy it thought dead (a stall of more than the ttl): the update touched no row;
                    # registered again at once, or this copy would get no broadcast ever again
                    return await db.query(f"SELECT {q('Name')} FROM {t('EventGroups')} WHERE {q('Name')} IN ({_marks(len(names))})", names)

                present = await self._session(touch)
                if len(present) < len(names):
                    self._registered = False
                    self._healthy(False, "events database: this copy was removed by another copy; registering again")
                    await self._register()
            await self.remove_dead_copies()
            now = self._now().timestamp() * 1000
            if retention or now >= self._next_retention_at:
                self._next_retention_at = now + HOUR_MS
                await self.run_retention()
            self._healthy(True)
        except Exception as err:  # noqa: BLE001
            self._healthy(False, f"events database: {err}")
            if self._host:
                self._host.log_warn(f"events database maintenance failed: {err}")

    async def remove_dead_copies(self) -> int:
        """Instance groups not seen for the ttl belong to dead copies: they go with their deliveries."""
        cutoff = self._iso(-self.instance_ttl_ms)

        async def work(db: QdSqlSession, t: Callable, q: Callable) -> int:
            dead = await db.query(f"SELECT {q('Name')} FROM {t('EventGroups')} WHERE {q('Kind')} = 'instance' AND {q('SeenAt')} < ? AND {q('Name')} <> ?", [cutoff, self._instance_name])
            for r in dead:
                await db.query(f"DELETE FROM {t('EventDeliveries')} WHERE {q('GroupName')} = ?", [str(r["Name"])])
                await db.query(f"DELETE FROM {t('EventGroups')} WHERE {q('Name')} = ? AND {q('Kind')} = 'instance' AND {q('SeenAt')} < ?", [str(r["Name"]), cutoff])
            self._cache = None
            return len(dead)

        return await self._session(work)

    async def run_retention(self) -> int:
        """Events older than the retention that no group has left to deliver, 1,000 per statement; groups nobody subscribed for a week with their dead letters."""
        cutoff = self._iso(-self.retention_hours * HOUR_MS)
        group_cutoff = self._iso(-self.group_ttl_ms)
        total = 0
        while True:
            async def batch(db: QdSqlSession, t: Callable, q: Callable) -> int:
                sql_page, params = _paging(db.dialect, RETENTION_BATCH)
                old = await db.query(f"SELECT e.{q('Id')} FROM {t('Events')} e WHERE e.{q('CreatedAt')} < ? AND NOT EXISTS (SELECT 1 FROM {t('EventDeliveries')} d WHERE d.{q('EventId')} = e.{q('Id')}) "
                                     f"ORDER BY e.{q('CreatedAt')}, e.{q('Id')}{sql_page}", [cutoff, *params])
                ids = [str(r["Id"]) for r in old]
                for part in _chunks(ids, IN_CHUNK):
                    await db.query(f"DELETE FROM {t('Events')} WHERE {q('Id')} IN ({_marks(len(part))})", part)
                return len(ids)

            deleted = await self._session(batch)
            total += deleted
            if deleted < RETENTION_BATCH:
                break

        async def forgotten(db: QdSqlSession, t: Callable, q: Callable) -> None:
            rows = await db.query(f"SELECT {q('Name')} FROM {t('EventGroups')} WHERE {q('Kind')} = 'group' AND {q('SeenAt')} < ?", [group_cutoff])
            for r in rows:
                await db.query(f"DELETE FROM {t('EventDeliveries')} WHERE {q('GroupName')} = ?", [str(r["Name"])])
                await db.query(f"DELETE FROM {t('EventGroups')} WHERE {q('Name')} = ? AND {q('SeenAt')} < ?", [str(r["Name"]), group_cutoff])

        await self._session(forgotten)
        self._cache = None
        return total

    # -- stats, dead letters ------------------------------------------------------------------------------------------------

    async def stats(self) -> QdEventTransportStats:
        async def work(db: QdSqlSession, t: Callable, q: Callable) -> QdEventTransportStats:
            now = self._iso()
            group_rows = await db.query(f"SELECT {q('Name')}, {q('Pattern')}, {q('Source')}, {q('Kind')}, {q('MaxAttempts')}, {q('State')}, {q('SeenAt')}, {q('DeliveredAt')}, {q('DeclarationJson')} FROM {t('EventGroups')}")
            by_status = await db.query(f"SELECT {q('GroupName')}, {q('Status')}, COUNT(*) AS {q('N')} FROM {t('EventDeliveries')} GROUP BY {q('GroupName')}, {q('Status')}")
            live = await db.query(f"SELECT {q('GroupName')}, COUNT(*) AS {q('N')} FROM {t('EventDeliveries')} WHERE {q('Status')} = 'pending' AND {q('LeaseUntil')} >= ? GROUP BY {q('GroupName')}", [now])

            def count(rows: list, group: str, status: Optional[str] = None) -> int:
                return sum(int(r["N"] or 0) for r in rows if str(r["GroupName"]) == group and (status is None or str(r["Status"]) == status))

            live_since = self._iso(-self.instance_ttl_ms)
            groups: list[QdEventGroupStats] = []
            for r in group_rows:
                if str(r["Kind"]) != "group":
                    continue
                name = str(r["Name"])
                in_flight = sum(int(x["N"] or 0) for x in live if str(x["GroupName"]) == name)
                local = self._local.get(name)
                delivered = (local.last_delivered_at if local else None) or (str(r["DeliveredAt"]) if r["DeliveredAt"] else None)
                declared = None
                if r.get("DeclarationJson"):
                    try:
                        declared = QdEventGroupDeclaration.from_dict(json.loads(str(r["DeclarationJson"])))
                    except ValueError:
                        declared = None
                groups.append(QdEventGroupStats(
                    group=name, pattern=str(r["Pattern"]), source=str(r["Source"]), pending=max(0, count(by_status, name, "pending") - in_flight),
                    in_flight=in_flight, dead=count(by_status, name, "dead"), last_delivered_at=delivered, max_attempts=int(r["MaxAttempts"] or 0) or DEFAULT_EVENT_ATTEMPTS,
                    state="paused" if str(r["State"]) == "paused" else None, pause_durable=True, declaration=declared,
                ))
            groups.sort(key=lambda g: g.group)
            instances = sum(1 for r in group_rows if str(r["Kind"]) == "instance" and str(r["SeenAt"]) >= live_since)
            return QdEventTransportStats(name=self.name, durable=self.durable, groups=groups, instances=instances)

        return await self._session(work)

    async def dead_letters(self, group: str, page: int, size: int) -> tuple:
        async def work(db: QdSqlSession, t: Callable, q: Callable) -> tuple:
            rows_total = await db.query(f"SELECT COUNT(*) AS {q('N')} FROM {t('EventDeliveries')} WHERE {q('GroupName')} = ? AND {q('Status')} = 'dead'", [group])
            total = int(rows_total[0]["N"] or 0) if rows_total else 0
            sql_page, params = _paging(db.dialect, size, (max(page, 1) - 1) * size)
            rows = await db.query(
                f"SELECT d.{q('Attempts')}, d.{q('Error')}, d.{q('FailedAt')}, e.{q('Id')} AS {q('EventId')}, e.{q('Type')}, e.{q('Source')}, e.{q('Timestamp')}, e.{q('DataJson')}, e.{q('AudienceJson')}, "
                f"e.{q('CorrelationId')}, e.{q('CausationId')}, e.{q('Hops')}, e.{q('RequestedAt')} FROM {t('EventDeliveries')} d INNER JOIN {t('Events')} e ON e.{q('Id')} = d.{q('EventId')} "
                f"WHERE d.{q('GroupName')} = ? AND d.{q('Status')} = 'dead' ORDER BY d.{q('FailedAt')} DESC, d.{q('Id')}{sql_page}", [group, *params])
            return [QdEventDeadLetter(id=str(r["EventId"]), group=group, event=_event_of(r), attempts=int(r["Attempts"] or 0), error=str(r["Error"] or "")[:MAX_ERROR_CHARS],
                                       failed_at=str(r["FailedAt"] or "")) for r in rows], total

        return await self._session(work)

    async def _dead_ids(self, group: str, ids: Optional[list], limit: Optional[int] = None, before: Optional[str] = None) -> list[str]:
        async def work(db: QdSqlSession, t: Callable, q: Callable) -> list[str]:
            if ids is None:
                sql_page, page = _paging(db.dialect, limit, 0) if limit else ("", [])
                cut = f" AND {q('FailedAt')} < ?" if before else ""
                return [str(r["EventId"]) for r in await db.query(
                    f"SELECT {q('EventId')} FROM {t('EventDeliveries')} WHERE {q('GroupName')} = ? AND {q('Status')} = 'dead'{cut} ORDER BY {q('FailedAt')}, {q('Id')}{sql_page}",
                    [group, *([before] if before else []), *page])]
            found: list[str] = []
            for part in _chunks(list(ids), IN_CHUNK):
                found.extend(str(r["EventId"]) for r in await db.query(
                    f"SELECT {q('EventId')} FROM {t('EventDeliveries')} WHERE {q('GroupName')} = ? AND {q('Status')} = 'dead' AND {q('EventId')} IN ({_marks(len(part))})", [group, *part]))
            return found[:limit] if limit else found

        return await self._session(work)

    async def replay(self, group: str, ids: Optional[list] = None, limit: Optional[int] = None, before: Optional[str] = None) -> int:
        chosen = await self._dead_ids(group, ids, limit, before)

        async def work(db: QdSqlSession, t: Callable, q: Callable) -> None:
            for part in _chunks(chosen, IN_CHUNK):
                await db.query(
                    f"UPDATE {t('EventDeliveries')} SET {q('Status')} = 'pending', {q('Attempts')} = 0, {q('AvailableAt')} = ?, {q('Error')} = NULL, {q('FailedAt')} = NULL, {q('ClaimToken')} = NULL, "
                    f"{q('LeaseUntil')} = NULL WHERE {q('GroupName')} = ? AND {q('Status')} = 'dead' AND {q('EventId')} IN ({_marks(len(part))})", [self._iso(), group, *part])

        await self._session(work)
        if chosen:
            self._wake_groups([group])
        return len(chosen)

    async def discard(self, group: str, ids: Optional[list] = None, limit: Optional[int] = None, before: Optional[str] = None) -> int:
        chosen = await self._dead_ids(group, ids, limit, before)

        async def work(db: QdSqlSession, t: Callable, q: Callable) -> None:
            for part in _chunks(chosen, IN_CHUNK):
                await db.query(f"DELETE FROM {t('EventDeliveries')} WHERE {q('GroupName')} = ? AND {q('Status')} = 'dead' AND {q('EventId')} IN ({_marks(len(part))})", [group, *part])

        await self._session(work)
        return len(chosen)


def _audience_json(audience: Any) -> dict:
    return audience.to_dict() if hasattr(audience, "to_dict") else (audience or {})


def _event_of(r: dict) -> QdEvent:
    def parse(text: Any, fallback: Any) -> Any:
        try:
            return fallback if text is None else json.loads(str(text))
        except ValueError:
            return fallback

    data = parse(r.get("DataJson"), {})
    audience = parse(r.get("AudienceJson"), {})
    return QdEvent(
        id=str(r["EventId"]), type=str(r["Type"]), source=str(r["Source"]), timestamp=str(r["Timestamp"]), data=data if isinstance(data, dict) else {},
        audience=QdEventAudience.from_dict(audience if isinstance(audience, dict) else {}), hops=int(r.get("Hops") or 0),
        correlation_id=str(r["CorrelationId"]) if r.get("CorrelationId") else None, causation_id=str(r["CausationId"]) if r.get("CausationId") else None,
        requested_at=str(r["RequestedAt"]) if r.get("RequestedAt") else None,
    )
