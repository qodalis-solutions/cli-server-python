"""The delayed events in a database (contract 28.1 and 30): any copy claims a due row with a conditional update (the claim lasts a minute, then another
copy may take it), publishes it as an ordinary event and deletes the row.  Retention never touches the table.  At most 100,000 rows."""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Awaitable, Callable, Optional

from qodalis_server_abstractions import QdTableNameOptions, qd_table_name
from qodalis_server_abstractions.events import (
    MAX_DATABASE_SCHEDULED,
    QdScheduledClaim,
    QdScheduledEvent,
    QdScheduledLimits,
)

from .connection import QdSqlConnection, QdSqlSession
from .dialects import column_exists, quote_ident, quote_table, table_exists
from .sources import QdMigration, CodeSource, code_source

__all__ = ["DatabaseScheduledEventStore", "SCHEDULED_MIGRATION_SOURCE", "create_scheduled_events_table", "is_unique_violation", "scheduled_events_migrations"]

#: The migration source of the scheduled events table (``qd-events-scheduled``), for a database that is not the events database (RabbitMQ with a schedule database).
SCHEDULED_MIGRATION_SOURCE = "qd-events-scheduled"

_TYPES = {
    "postgres": {"key": "varchar(64)", "short": "varchar(200)", "long": "text", "time": "varchar(30)", "int": "integer"},
    "mysql": {"key": "varchar(64)", "short": "varchar(200)", "long": "longtext", "time": "varchar(30)", "int": "int"},
    "mssql": {"key": "nvarchar(64)", "short": "nvarchar(200)", "long": "nvarchar(max)", "time": "varchar(30)", "int": "int"},
    "sqlite": {"key": "TEXT", "short": "TEXT", "long": "TEXT", "time": "TEXT", "int": "INTEGER"},
}
IN_CHUNK = 400


def _codes(err: BaseException) -> list[str]:
    out = [str(getattr(err, name, "")) for name in ("sqlstate", "pgcode", "code", "errno", "number")]
    args = getattr(err, "args", ())
    if args and isinstance(args[0], int):
        out.append(str(args[0]))
    return out


def is_unique_violation(err: Any) -> bool:
    """True for the error a database raises when a unique or primary key is violated (PostgreSQL, MySQL, SQL Server, SQLite)."""
    if not isinstance(err, BaseException):
        return False
    if any(code in ("23505", "1062", "2627", "2601") for code in _codes(err)):
        return True
    text = str(err).lower()
    if type(err).__name__ == "IntegrityError" and ("unique" in text or "primary key" in text or "duplicate" in text):
        return True  # SQLite: "UNIQUE constraint failed: ..."
    return "unique violation" in text or "duplicate key" in text or "duplicate entry" in text


def _table_options(table_prefix: Optional[str], schema: Optional[str], tables: Optional[dict]) -> QdTableNameOptions:
    return QdTableNameOptions(table_prefix=table_prefix, tables=dict(tables or {}), schema=schema)


async def create_scheduled_events_table(db: QdSqlSession, table_prefix: Optional[str] = None, schema: Optional[str] = None, tables: Optional[dict] = None) -> None:
    """Creates ``QdScheduledEvents`` (when it is not there): the delayed events waiting for their time (contract 28.1)."""
    table = qd_table_name("ScheduledEvents", _table_options(table_prefix, schema, tables))
    d = db.dialect
    t = _TYPES[d]

    def q(name: str) -> str:
        return quote_ident(d, name)

    if await table_exists(db, table, schema):
        # A table made before ``RequestedBy`` (the owner of a row, for the per-caller cap) gets the column
        if not await column_exists(db, table, "RequestedBy", schema):
            await db.exec(f"ALTER TABLE {quote_table(d, table, schema)} ADD {q('RequestedBy')} {t['short']} NULL")
        return

    def col(name: str, kind: str, null: bool = False) -> str:
        return f"{q(name)} {kind} {'NULL' if null else 'NOT NULL'}"

    columns = [
        col("Id", t["short"]), col("Type", t["short"]), col("Source", t["short"]), col("DataJson", t["long"]), col("AudienceJson", t["long"]),
        col("CorrelationId", t["short"], True), col("CausationId", t["short"], True), col("Hops", t["int"]), col("NotBefore", t["time"]), col("RequestedAt", t["time"]),
        col("RequestedBy", t["short"], True), col("ClaimToken", t["key"], True), col("LeaseUntil", t["time"], True), col("CreatedAt", t["time"]),
        f"CONSTRAINT {q('PK_' + table)} PRIMARY KEY ({q('Id')})",
    ]
    await db.exec(f"CREATE TABLE {quote_table(d, table, schema)} ({', '.join(columns)})")
    await db.exec(f"CREATE INDEX {q(f'IX_{table}_NotBefore')} ON {quote_table(d, table, schema)} ({q('NotBefore')})")


async def _upgrade(db: QdSqlSession, table: str, schema: Optional[str]) -> None:
    from .table_renames import rewrite_stored_sources, rewrite_stored_text

    await rewrite_stored_sources(db, table, "Source", schema)
    await rewrite_stored_text(db, table, ["DataJson"], schema)


def scheduled_events_migrations(table_prefix: Optional[str] = None, schema: Optional[str] = None, tables: Optional[dict] = None) -> CodeSource:
    """The table as a migration source of its own (a database that does not hold the events)."""
    table = qd_table_name("ScheduledEvents", _table_options(table_prefix, schema, tables))

    async def up(db: QdSqlSession) -> None:
        await create_scheduled_events_table(db, table_prefix, schema, tables)

    async def down(db: QdSqlSession) -> None:
        await db.exec(f"DROP TABLE IF EXISTS {quote_table(db.dialect, table, schema)}")

    return code_source(SCHEDULED_MIGRATION_SOURCE, [QdMigration(id="1", name="scheduled events", up=up, down=down)]).owning([table], lambda db: _upgrade(db, table, schema))


def _marks(n: int) -> str:
    return ", ".join("?" for _ in range(n))


def _chunks(items: list, size: int) -> list[list]:
    return [items[i:i + size] for i in range(0, len(items), size)]


def _iso(d: datetime) -> str:
    d = d.astimezone(timezone.utc)
    return d.strftime("%Y-%m-%dT%H:%M:%S.") + f"{d.microsecond // 1000:03d}Z"


class DatabaseScheduledEventStore:
    """``IQdScheduledEventStore`` in a database."""

    durable = True
    limit = MAX_DATABASE_SCHEDULED

    def __init__(self, connection: QdSqlConnection, table_prefix: Optional[str] = None, schema: Optional[str] = None, tables: Optional[dict] = None,
                 ready: Optional[Callable[[], Awaitable[Any]]] = None, clock: Any = None) -> None:
        """``ready()`` resolves once the table exists (the transport's migrations, or the runner of its own source); ``clock`` (tests) replaces the database's time."""
        self._connection = connection
        self._table = qd_table_name("ScheduledEvents", _table_options(table_prefix, schema, tables))
        self._schema = schema
        self._ready = ready
        self._clock = clock

    async def _session(self, fn: Any) -> Any:
        if self._ready is not None:
            await self._ready()
        async with self._connection.session() as db:
            d = db.dialect
            return await fn(db, quote_table(d, self._table, self._schema), lambda n: quote_ident(d, n))

    async def _now(self, db: QdSqlSession) -> datetime:
        """The time every comparison uses (contract 30): the database's own current time, so copies whose clocks differ agree on what is due and on when a claim
        lapses.  A ``clock`` given to the store (tests) replaces it."""
        if self._clock is not None:
            return self._clock()
        sql = {
            "postgres": "SELECT to_char(now() AT TIME ZONE 'UTC', 'YYYY-MM-DD\"T\"HH24:MI:SS.MS\"Z\"') AS t",
            "mysql": "SELECT DATE_FORMAT(UTC_TIMESTAMP(3), '%Y-%m-%dT%H:%i:%s.%fZ') AS t",
            "mssql": "SELECT FORMAT(SYSUTCDATETIME(), 'yyyy-MM-ddTHH:mm:ss.fffZ') AS t",
            "sqlite": "SELECT strftime('%Y-%m-%dT%H:%M:%fZ', 'now') AS t",
        }[db.dialect]
        rows = await db.query(sql)
        text = str(rows[0]["t"]) if rows else ""
        try:
            import re

            return datetime.fromisoformat(re.sub(r"(\.\d{3})\d*Z$", r"\1+00:00", text).replace("Z", "+00:00"))
        except ValueError:
            return datetime.now(timezone.utc)

    @staticmethod
    def _page(dialect: str, take: int, skip: int) -> tuple[str, list[int]]:
        return (" OFFSET ? ROWS FETCH NEXT ? ROWS ONLY", [skip, take]) if dialect == "mssql" else (" LIMIT ? OFFSET ?", [take, skip])

    @staticmethod
    def _event_of(r: dict) -> QdScheduledEvent:
        def parse(text: Any, fallback: Any) -> Any:
            try:
                return json.loads(str(text))
            except ValueError:
                return fallback

        return QdScheduledEvent(
            id=str(r["Id"]), type=str(r["Type"]), source=str(r["Source"]), data=parse(r["DataJson"], {}), audience=parse(r["AudienceJson"], {}),
            hops=int(r["Hops"] or 0), not_before=str(r["NotBefore"]), requested_at=str(r["RequestedAt"]),
            requested_by=str(r["RequestedBy"]) if r.get("RequestedBy") else None,
            correlation_id=str(r["CorrelationId"]) if r.get("CorrelationId") else None, causation_id=str(r["CausationId"]) if r.get("CausationId") else None,
        )

    async def add(self, e: QdScheduledEvent, limits: QdScheduledLimits) -> str:
        """One conditional insert: the row goes in only while the table is under ``max_rows`` and the caller under ``max_owner_rows`` (the counts are part of the
        statement, so the caps hold without a count-then-insert gap).  The same id answers ``exists``."""

        async def run(db: QdSqlSession, t: str, q: Any) -> str:
            async def has() -> bool:
                return len(await db.query(f"SELECT {q('Id')} FROM {t} WHERE {q('Id')} = ?", [e.id])) > 0

            if await has():
                return "exists"
            columns = ["Id", "Type", "Source", "DataJson", "AudienceJson", "CorrelationId", "CausationId", "Hops", "NotBefore", "RequestedAt", "RequestedBy", "CreatedAt"]
            # PostgreSQL cannot tell the type of a bare parameter in a SELECT list
            pg = db.dialect == "postgres"
            place = [("CAST(? AS integer)" if pg else "?") if c == "Hops" else ("CAST(? AS text)" if pg else "?") for c in columns]
            owner = f" AND (SELECT COUNT(*) FROM {t} WHERE {q('RequestedBy')} = ?) < ?" if e.requested_by else ""
            params: list[Any] = [
                e.id, e.type, e.source, json.dumps(e.data or {}, separators=(",", ":"), default=str), json.dumps(e.audience or {}, separators=(",", ":")),
                e.correlation_id, e.causation_id, e.hops, e.not_before, e.requested_at, e.requested_by, _iso(await self._now(db)), limits.max_rows,
                *([e.requested_by, limits.max_owner_rows] if e.requested_by else []),
            ]
            source = " FROM DUAL" if db.dialect == "mysql" else ""
            try:
                await db.query(f"INSERT INTO {t} ({', '.join(q(c) for c in columns)}) SELECT {', '.join(place)}{source} WHERE (SELECT COUNT(*) FROM {t}) < ?{owner}", params)
            except Exception as err:  # noqa: BLE001
                if is_unique_violation(err):
                    return "exists"
                raise
            if await has():
                return "added"
            # Not stored: the table is full, or this caller holds too many
            total = int((await db.query(f"SELECT COUNT(*) AS {q('N')} FROM {t}"))[0]["N"] or 0)
            return "full" if total >= limits.max_rows else "owner_full"

        return await self._session(run)

    async def count(self) -> int:
        return await self._session(lambda db, t, q: self._scalar(db, f"SELECT COUNT(*) AS {q('N')} FROM {t}", q))

    @staticmethod
    async def _scalar(db: QdSqlSession, sql: str, q: Any) -> int:
        return int((await db.query(sql))[0]["N"] or 0)

    async def get(self, id: str) -> Optional[QdScheduledEvent]:  # noqa: A002
        async def run(db: QdSqlSession, t: str, q: Any) -> Optional[QdScheduledEvent]:
            rows = await db.query(f"SELECT * FROM {t} WHERE {q('Id')} = ?", [id])
            return self._event_of(rows[0]) if rows else None

        return await self._session(run)

    async def counts_by_type(self) -> dict:
        async def run(db: QdSqlSession, t: str, q: Any) -> dict:
            return {str(r["Type"]): int(r["N"] or 0) for r in await db.query(f"SELECT {q('Type')}, COUNT(*) AS {q('N')} FROM {t} GROUP BY {q('Type')}")}

        return await self._session(run)

    async def list(self, pattern: Optional[str], skip: int, take: int) -> tuple:
        async def run(db: QdSqlSession, t: str, q: Any) -> tuple:
            # ``*`` is everything, ``ns:*`` a prefix (LIKE with the wildcards of the namespace escaped), anything else the exact type
            if not pattern or pattern == "*":
                where, params = "", []
            elif pattern.endswith(":*"):
                escaped = "".join("!" + c if c in "!%_" else c for c in pattern[:-1])
                where, params = f" WHERE {q('Type')} LIKE ? ESCAPE '!'", [f"{escaped}%"]
            else:
                where, params = f" WHERE {q('Type')} = ?", [pattern]
            total = int((await db.query(f"SELECT COUNT(*) AS {q('N')} FROM {t}{where}", params))[0]["N"] or 0)
            sql, page = self._page(db.dialect, take, skip)
            rows = await db.query(f"SELECT * FROM {t}{where} ORDER BY {q('NotBefore')}, {q('Id')}{sql}", [*params, *page])
            return [self._event_of(r) for r in rows], total

        return await self._session(run)

    async def cancel(self, id: str) -> bool:  # noqa: A002
        async def run(db: QdSqlSession, t: str, q: Any) -> bool:
            # Taken with a claim of its own, so a row that a copy is releasing is not cancelled (404: it goes out)
            token = str(uuid.uuid4())
            now = await self._now(db)
            await db.query(
                f"UPDATE {t} SET {q('ClaimToken')} = ?, {q('LeaseUntil')} = ? WHERE {q('Id')} = ? AND ({q('ClaimToken')} IS NULL OR {q('LeaseUntil')} < ?)",
                [token, _iso(now + timedelta(seconds=60)), id, _iso(now)],
            )
            mine = await db.query(f"SELECT {q('Id')} FROM {t} WHERE {q('Id')} = ? AND {q('ClaimToken')} = ?", [id, token])
            if not mine:
                return False
            await db.query(f"DELETE FROM {t} WHERE {q('Id')} = ? AND {q('ClaimToken')} = ?", [id, token])
            return True

        return await self._session(run)

    async def claim_due(self, now: datetime, limit: int, claim_ms: int) -> list:
        """``now`` is the calling copy's clock and is not used: the database's time decides what is due (contract 30)."""

        async def run(db: QdSqlSession, t: str, q: Any) -> list:
            at = await self._now(db)
            now_iso = _iso(at)
            token = str(uuid.uuid4())
            lease = _iso(at + timedelta(milliseconds=claim_ms))
            due = f"{q('NotBefore')} <= ? AND ({q('ClaimToken')} IS NULL OR {q('LeaseUntil')} < ?)"
            sql, page = self._page(db.dialect, limit, 0)
            candidates = await db.query(f"SELECT {q('Id')} FROM {t} WHERE {due} ORDER BY {q('NotBefore')}, {q('Id')}{sql}", [now_iso, now_iso, *page])
            if not candidates:
                return []
            ids = [str(r["Id"]) for r in candidates]
            for part in _chunks(ids, IN_CHUNK):
                # One conditional update: a row another copy claimed meanwhile no longer matches
                await db.query(f"UPDATE {t} SET {q('ClaimToken')} = ?, {q('LeaseUntil')} = ? WHERE {q('Id')} IN ({_marks(len(part))}) AND {due}", [token, lease, *part, now_iso, now_iso])
            rows = await db.query(f"SELECT * FROM {t} WHERE {q('ClaimToken')} = ? ORDER BY {q('NotBefore')}, {q('Id')}", [token])
            return [QdScheduledClaim(event=self._event_of(r), token=token) for r in rows]

        return await self._session(run)

    async def complete(self, claim: QdScheduledClaim) -> None:
        await self._session(lambda db, t, q: db.query(f"DELETE FROM {t} WHERE {q('Id')} = ? AND {q('ClaimToken')} = ?", [claim.event.id, claim.token]))

    async def unclaim(self, claim: QdScheduledClaim) -> None:
        await self._session(
            lambda db, t, q: db.query(f"UPDATE {t} SET {q('ClaimToken')} = NULL, {q('LeaseUntil')} = NULL WHERE {q('Id')} = ? AND {q('ClaimToken')} = ?", [claim.event.id, claim.token]),
        )
