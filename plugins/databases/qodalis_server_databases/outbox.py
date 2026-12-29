"""The event outbox of one database (contract section 7): ``enqueue(session, ...)`` writes the event in the caller's transaction, a relay publishes the rows to
the events transport in order and deletes them.  One relay at a time per database (the migration lock ``qd-outbox:<database>``, held while relaying; SQLite has one
writer and needs none).  A row stays when the transport refuses."""

from __future__ import annotations

import asyncio
import logging
import json
import time
import uuid
from datetime import datetime, timezone
from typing import Any, Callable, Optional

from qodalis_server_abstractions import QdTableNameOptions, qd_table_name
from qodalis_server_abstractions.events import (
    MAX_SCHEDULED_DATA_BYTES, QdEventAudience, QdEventPublishOptions, iso_from_ms, resolve_event_delay, scheduled_data_size,
)

from .connection import QdSqlSession
from .dialects import acquire_lock, quote_ident, quote_table, release_lock, table_exists
from .runner import QdMigrationDatabaseOptions, QdMigrationRunner, QdMigrationRunOptions
from .sources import QdMigration, CodeSource, code_source

__all__ = ["QdEventOutbox", "OUTBOX_MIGRATION_SOURCE", "outbox_migrations"]

#: The migration source of the outbox table, added to a database the first time its outbox is used.
OUTBOX_MIGRATION_SOURCE = "qd-events-outbox"

_TYPES = {
    "postgres": {"short": "varchar(200)", "long": "text", "time": "varchar(30)"},
    "mysql": {"short": "varchar(200)", "long": "longtext", "time": "varchar(30)"},
    "mssql": {"short": "nvarchar(200)", "long": "nvarchar(max)", "time": "varchar(30)"},
    "sqlite": {"short": "TEXT", "long": "TEXT", "time": "TEXT"},
}

_last_stamp = 0.0


#: How long a row the store for delayed events could not take is left alone.
DEFER_SECONDS = 30.0


def _stamp() -> str:
    """ISO times that never repeat inside this process, so rows enqueued in one millisecond keep their order."""
    global _last_stamp
    _last_stamp = max(time.time() * 1000, _last_stamp + 1)
    return datetime.fromtimestamp(_last_stamp / 1000, tz=timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _table(options: QdMigrationDatabaseOptions) -> str:
    return qd_table_name("EventOutbox", QdTableNameOptions(table_prefix=options.table_prefix, tables=dict(options.tables or {}), schema=options.schema))


async def _upgrade(db: QdSqlSession, table: str, schema: Optional[str]) -> None:
    """The events waiting to be published hold their source in their options."""
    from .table_renames import rewrite_stored_text

    await rewrite_stored_text(db, table, ["OptionsJson", "DataJson"], schema)


def outbox_migrations(options: QdMigrationDatabaseOptions) -> CodeSource:
    """``QdEventOutbox``: the events written in the transaction of a change and not yet relayed."""
    table = _table(options)
    schema = options.schema

    async def up(db: QdSqlSession) -> None:
        d = db.dialect
        t = _TYPES[d]

        def q(name: str) -> str:
            return quote_ident(d, name)

        if await table_exists(db, table, schema):
            return

        def col(name: str, kind: str) -> str:
            return f"{q(name)} {kind} NOT NULL"

        cols = [col("Id", t["short"]), col("Type", t["short"]), col("DataJson", t["long"]), col("AudienceJson", t["long"]), col("OptionsJson", t["long"]), col("CreatedAt", t["time"]),
                f"CONSTRAINT {q('PK_' + table)} PRIMARY KEY ({q('Id')})"]
        await db.exec(f"CREATE TABLE {quote_table(d, table, schema)} ({', '.join(cols)})")
        await db.exec(f"CREATE INDEX {q(f'IX_{table}_CreatedAt')} ON {quote_table(d, table, schema)} ({q('CreatedAt')})")

    async def down(db: QdSqlSession) -> None:
        await db.exec(f"DROP TABLE IF EXISTS {quote_table(db.dialect, table, schema)}")

    return code_source(OUTBOX_MIGRATION_SOURCE, [QdMigration(id="1", name="event outbox", up=up, down=down)]).owning([table], lambda db: _upgrade(db, table, options.schema))


class _PluginHandle:
    """The handle of one plugin: every event it enqueues is stamped with its ``source``, whatever the options say."""

    def __init__(self, outbox: "QdEventOutbox", source: str) -> None:
        self.database = outbox.database
        self._outbox, self._source = outbox, source

    async def enqueue(self, session: QdSqlSession, type: str, data: Optional[dict] = None, audience: Optional[QdEventAudience] = None,  # noqa: A002
                      options: Optional[QdEventPublishOptions] = None, delay_seconds: Optional[float] = None) -> str:
        from dataclasses import replace

        return await self._outbox.enqueue(session, type, data, audience, replace(options or QdEventPublishOptions(), source=self._source), delay_seconds)

    async def ready(self) -> None:
        await self._outbox.ready()


class QdEventOutbox:
    """The outbox of one database; ``relay()`` answers where rows are published (the server's relay), ``None`` while there is none."""

    def __init__(self, database: str, runner: QdMigrationRunner, relay: Callable[[], Any], *, relay_ms: float = 1000, batch: int = 100,
                 on_error: Optional[Callable[..., None]] = None) -> None:
        self.database = database
        self._runner, self._relay, self.relay_ms, self.batch = runner, relay, relay_ms, batch
        self._on_error = on_error
        self._table = _table(runner.options)
        self._schema = runner.options.schema
        source = outbox_migrations(runner.options)
        # The databases page shows the source; its own runner applies it now (the main runner would apply every pending migration)
        try:
            runner.add_source(source)
        except ValueError:
            pass  # already added
        self._source = source
        self._ready: Optional["asyncio.Future[None]"] = None
        self._task: Optional["asyncio.Task[None]"] = None
        self._relaying: Optional["asyncio.Future[int]"] = None
        #: Rows removed since the start because the bus refused them for good (the stamped source does not own the type, a limit, too many hops).
        self.refused = 0
        #: Rows the store for delayed events could not take now (it is full): kept, skipped until the time here (monotonic seconds), so the rows behind them go on.
        self._deferred: dict[str, float] = {}

    def ready(self) -> "asyncio.Future[None]":
        # A failed schema check is never remembered (contract 23): the next cycle checks again
        if self._ready is not None and self._ready.done() and (self._ready.cancelled() or self._ready.exception() is not None):
            self._ready = None
        if self._ready is None:
            async def run() -> None:
                own = QdMigrationRunner(f"{self.database}:outbox", QdMigrationDatabaseOptions(
                    self._runner.options.connection, table_prefix=self._runner.options.table_prefix, schema=self._runner.options.schema, tables=self._runner.options.tables))
                own.add_source(self._source)
                run_ = await own.up(QdMigrationRunOptions(trigger="startup", wait=True))
                if getattr(run_, "status", None) == "failed":
                    raise RuntimeError(f"event outbox schema: {getattr(run_, 'error', '')}")

            self._ready = asyncio.ensure_future(run())
        return self._ready

    def for_source(self, source: str) -> _PluginHandle:
        """The handle of one plugin: every event it enqueues is stamped with ``source``, so it cannot enqueue as another plugin."""
        return _PluginHandle(self, source)

    async def enqueue(self, session: QdSqlSession, type: str, data: Optional[dict] = None, audience: Optional[QdEventAudience] = None,  # noqa: A002
                      options: Optional[QdEventPublishOptions] = None, delay_seconds: Optional[float] = None) -> str:
        """Writes the event in the caller's transaction (the caller owns it: the row appears with the change and goes with a rollback); answers the event id.
        The relay publishes it as ``options.source`` (default ``core``) with the given id.  ``delay_seconds`` (at most 7 days): the outbox stores the
        absolute time (``not_before``, computed here), so an outage of the relay does not push the event later: a row relayed after its time is published at
        once; before it, the event waits in the scheduled events store (contract 28.1)."""
        from dataclasses import fields

        event_id = (options.id if options else None) or str(uuid.uuid4())
        rest = {f.name: getattr(options, f.name) for f in fields(options) if f.name != "id" and getattr(options, f.name) is not None} if options else {}
        if delay_seconds is not None and rest.get("not_before") is not None:
            raise ValueError("give not_before or delay_seconds, not both")
        # The absolute time and the time it was asked for are fixed now, in the caller's transaction
        now_ms = time.time() * 1000
        delay = resolve_event_delay(rest.get("not_before"), delay_seconds, now_ms)
        if not delay["ok"]:
            raise ValueError(delay["message"])
        if delay.get("notBefore"):
            # What is knowable now is refused in the caller's transaction, not at relay time (contract 32): no store for delayed events, data over 16 KB
            relay = self._relay()
            if relay is not None and getattr(relay, "delays_supported", True) is False:
                raise ValueError("delay_needs_database: the events transport has no database to hold delayed events")
            if scheduled_data_size(data or {}) > MAX_SCHEDULED_DATA_BYTES:
                raise ValueError(f"the data of a delayed event is at most {MAX_SCHEDULED_DATA_BYTES // 1024} KB")
            rest["not_before"] = delay["notBefore"]
            rest["requested_at"] = iso_from_ms(now_ms)
        else:
            rest.pop("not_before", None)
        d = session.dialect
        cols = ["Id", "Type", "DataJson", "AudienceJson", "OptionsJson", "CreatedAt"]
        await session.query(
            f"INSERT INTO {quote_table(d, self._table, self._schema)} ({', '.join(quote_ident(d, c) for c in cols)}) VALUES (?, ?, ?, ?, ?, ?)",
            [event_id, type, json.dumps(data or {}, separators=(",", ":"), default=str), json.dumps(audience.to_dict() if audience else {}, separators=(",", ":")),
             json.dumps(rest, separators=(",", ":"), default=str), _stamp()],
        )
        return event_id

    @property
    def is_running(self) -> bool:
        """The relay is on."""
        return self._task is not None and not self._task.done()

    def start(self) -> None:
        """Starts relaying every ``relay_ms``."""
        if self._task is not None:
            return

        async def loop() -> None:
            failures = 0
            while True:
                # A failing cycle backs off (up to a minute) and is logged; the loop never ends silently
                await asyncio.sleep(min(self.relay_ms * (2 ** min(failures, 6)), 60_000) / 1000)
                try:
                    await self.relay_once()
                    failures = 0
                except asyncio.CancelledError:
                    raise
                except Exception as err:  # noqa: BLE001
                    failures += 1
                    logging.getLogger(__name__).warning("event outbox %s: a relay cycle failed (attempt %d): %s", self.database, failures, err)

        self._task = asyncio.ensure_future(loop())

    def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
        self._task = None

    def relay_once(self) -> "asyncio.Future[int]":
        """One relay cycle: up to ``batch`` rows, oldest first.  Answers how many were relayed (0 when another copy holds the lock)."""
        if self._relaying is None or self._relaying.done():
            async def cycle_and_clear() -> int:
                try:
                    return await self._cycle()
                finally:
                    self._relaying = None

            self._relaying = asyncio.ensure_future(cycle_and_clear())
        return self._relaying

    async def _cycle(self) -> int:
        await self.ready()
        relay = self._relay()
        if relay is None:
            return 0
        connection = self._runner.options.connection
        # SQLite: no lock, and no session held while publishing (the transport may use the same connection)
        if connection.dialect == "sqlite":
            async def use(fn: Callable) -> Any:
                async with connection.session() as db:
                    return await fn(db)

            return await self._relay_rows(relay, use)
        async with connection.session() as db:
            key = f"qd-outbox:{self.database}"
            if not await acquire_lock(db, key, False):
                return 0
            try:
                async def use(fn: Callable) -> Any:
                    return await fn(db)

                return await self._relay_rows(relay, use)
            finally:
                try:
                    await release_lock(db, key)
                except Exception:  # noqa: BLE001
                    pass

    async def _relay_rows(self, relay: Any, use: Callable) -> int:
        async def read(db: QdSqlSession) -> list:
            d = db.dialect
            q = lambda n: quote_ident(d, n)  # noqa: E731
            page = " OFFSET 0 ROWS FETCH NEXT ? ROWS ONLY" if d == "mssql" else " LIMIT ?"
            return await db.query(f"SELECT {', '.join(q(c) for c in ('Id', 'Type', 'DataJson', 'AudienceJson', 'OptionsJson'))} FROM {quote_table(d, self._table, self._schema)} "
                                  f"ORDER BY {q('CreatedAt')}, {q('Id')}{page}", [self.batch + len(self._deferred)])

        now = time.monotonic()
        self._deferred = {i: t for i, t in self._deferred.items() if t > now}
        rows = [r for r in await use(read) if str(r["Id"]) not in self._deferred][: self.batch]
        if not rows:
            return 0

        def parse(text: Any, fallback: Any) -> Any:
            try:
                return json.loads(str(text))
            except ValueError:
                return fallback

        def options_of(r: dict) -> QdEventPublishOptions:
            raw = parse(r["OptionsJson"], {})
            names = set(QdEventPublishOptions.__dataclass_fields__)
            return QdEventPublishOptions(**{**{k: v for k, v in raw.items() if k in names}, "id": str(r["Id"])})

        # Started in order, so one transport batch keeps it; a refused row stays, the others are deleted
        results = await asyncio.gather(*[relay.publish(str(r["Type"]), parse(r["DataJson"], {}), QdEventAudience.from_dict(parse(r["AudienceJson"], {})), options_of(r)) for r in rows],
                                       return_exceptions=True)
        refused_for_good = [isinstance(x, BaseException) and getattr(x, "refused", False) is True for x in results]
        self.refused += sum(refused_for_good)
        for r, x, gone in zip(rows, results, refused_for_good):
            if gone and self._on_error:
                self._on_error(f"outbox event {r['Type']} ({r['Id']}) was removed: {x}")
        later = [isinstance(x, BaseException) and getattr(x, "retry_later", False) is True for x in results]
        for r, wait in zip(rows, later):
            if wait:
                self._deferred[str(r["Id"])] = now + DEFER_SECONDS
        if any(later) and self._on_error:
            self._on_error(f"the store for delayed events is full: {sum(later)} outbox event(s) wait, the rows behind them go on")
        done = [str(r["Id"]) for r, x, gone in zip(rows, results, refused_for_good) if not isinstance(x, BaseException) or gone]
        failed = [x for x, gone, wait in zip(results, refused_for_good, later) if isinstance(x, BaseException) and not gone and not wait]
        if failed and self._on_error:
            self._on_error(f"the events transport refused {len(failed)} outbox event(s): {failed[0]}", failed[0])
        if done:
            async def delete(db: QdSqlSession) -> None:
                d = db.dialect
                for i in range(0, len(done), 400):
                    part = done[i:i + 400]
                    await db.query(f"DELETE FROM {quote_table(d, self._table, self._schema)} WHERE {quote_ident(d, 'Id')} IN ({', '.join('?' for _ in part)})", part)

            await use(delete)
        return len(done)
