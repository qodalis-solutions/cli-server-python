"""The flows store on a relational database (PostgreSQL, MySQL, SQL Server, SQLite) through the databases plugin's connection: the
tables ``QdFlows``, ``...FlowVersions``, ``...FlowRuns`` and ``...FlowRunSteps`` created by the migration source ``qd-flows``.
Times are ISO 8601 UTC text (fixed width, so they sort and compare as text), documents JSON text."""

from __future__ import annotations

import asyncio
from datetime import datetime
import json
from typing import Any, Callable, Optional

from qodalis_server_databases import QdMigration, CodeSource, code_source, quote_ident, quote_table, table_exists, column_exists
from qodalis_server_databases.connection import QdSqlConnection, QdSqlSession
from qodalis_server_databases.dialects import TRANSACTION
from qodalis_server_databases.runner import QdMigrationDatabaseOptions, QdMigrationRunner, QdMigrationRunOptions
from qodalis_server_abstractions import QdTableNameOptions, qd_table_name

from qodalis_server_abstractions.definitions import actor_keys

from .db_errors import is_unique_violation
from .store import (
    ACTIVE_RUN_STATUSES,
    CLAIM_CANDIDATE_FACTOR,
    FINISHED_RUN_STATUSES,
    PRUNE_BATCH_SIZE,
    SLOT_RUN_STATUSES,
    FlowNameTakenError,
    FlowsStore,
    PageRequest,
    Record,
)

__all__ = ["FLOWS_MIGRATION_SOURCE", "FLOWS_TABLES", "SqlFlowsStore", "flows_migrations", "table_names"]

#: The migration source of the flows tables.
FLOWS_MIGRATION_SOURCE = "qd-flows"
#: Base names of the tables; the full name is the prefix (default ``Qd``) + ``Flows``, ``FlowVersions``, ...
FLOWS_TABLES = ("Flows", "FlowVersions", "FlowRuns", "FlowRunSteps", "FlowActions", "FlowTasks", "FlowTaskActors", "FlowHooks", "FlowEventWaits")

_TYPES = {
    "postgres": {"key": "varchar(64)", "short": "varchar(200)", "title": "varchar(500)", "long": "text", "time": "varchar(30)", "int": "integer"},
    "mysql": {"key": "varchar(64)", "short": "varchar(200)", "title": "varchar(500)", "long": "longtext", "time": "varchar(30)", "int": "int"},
    "mssql": {"key": "nvarchar(64)", "short": "nvarchar(200)", "title": "nvarchar(500)", "long": "nvarchar(max)", "time": "varchar(30)", "int": "int"},
    "sqlite": {"key": "TEXT", "short": "TEXT", "title": "TEXT", "long": "TEXT", "time": "TEXT", "int": "INTEGER"},
}

_CHUNK = 400
_EPOCH = "1970-01-01T00:00:00.000Z"

#: The columns of a flow row that are not documents (a list reads these).
_FLOW_LIST_COLUMNS = (
    "Id", "Name", "Title", "Description", "Enabled", "PublishedVersion", "DraftChanged", "TriggerType", "TriggerEvent", "TriggerCron", "TriggerTimeZone",
    "TriggerFilter", "MaxConcurrentRuns", "Overlap", "MaxQueued", "RunnersJson", "ScopePlugin", "ScopeId", "Origin", "OriginSource", "OriginDetail", "RecipeJson", "ContentHash", "Missing", "EnabledBySource",
    "LastTriggerErrorJson", "LastRunId", "LastRunStatus", "LastRunAt", "CreatedAt", "CreatedBy", "UpdatedAt", "UpdatedBy",
)
#: The columns of a run row that are not documents (``ErrorJson`` is small and shown).
_RUN_LIST_COLUMNS = ("Id", "FlowId", "FlowName", "FlowVersion", "Status", "ErrorJson", "CorrelationId", "Hops", "CancelRequested", "StartedBy", "CreatedAt", "StartedAt", "CompletedAt",
                     "Debug", "WaitKind", "WaitNodeId", "WaitSince", "WakeAt", "WaitRef", "WaitDetail", "WaitDataJson")
_VERSION_LIST_COLUMNS = ("FlowId", "Version", "Note", "PublishedAt", "PublishedBy")


async def index_exists(db: QdSqlSession, table: str, index: str, schema: Optional[str] = None) -> bool:
    """Whether the index exists (the site migrations have the same helper): a step that stopped half way on an engine whose DDL commits at once (MySQL) is run again."""
    d = db.dialect
    if d == "postgres":
        return bool(await db.query("SELECT 1 FROM pg_indexes WHERE tablename = ? AND indexname = ? AND schemaname = COALESCE(?, current_schema())", [table, index, schema]))
    if d == "mysql":
        return bool(await db.query("SELECT 1 FROM information_schema.statistics WHERE table_name = ? AND index_name = ? AND table_schema = DATABASE()", [table, index]))
    if d == "mssql":
        return bool(await db.query("SELECT 1 AS x FROM sys.indexes WHERE name = ? AND object_id = OBJECT_ID(?)", [index, f"{schema}.{table}" if schema else table]))
    return bool(await db.query("SELECT 1 FROM sqlite_master WHERE type = 'index' AND name = ? AND tbl_name = ?", [index, table]))


def table_names(table_prefix: Optional[str] = None, schema: Optional[str] = None, tables: Optional[dict[str, str]] = None) -> dict[str, str]:
    """``{base: table name}`` for every table of the plugin."""
    options = QdTableNameOptions(table_prefix=table_prefix, tables=dict(tables or {}), schema=schema)
    return {base: qd_table_name(base, options) for base in FLOWS_TABLES}


def _upgrade_names(names: dict[str, str], schema: Optional[str]):
    """The first start of 3.1: the old names inside a flow (its trigger filter, the draft and every published definition, the source of a flow from code)."""
    async def upgrade(db: QdSqlSession) -> None:
        from qodalis_server_abstractions import previous_names
        from qodalis_server_databases import rewrite_column, rewrite_event_types, rewrite_stored_documents

        # Only a field whose whole value is a name the server assigned, and the keys event, permission and permissions of a document; TriggerFilter is
        # an expression an author wrote and stays
        await rewrite_event_types(db, names["Flows"], "TriggerEvent", schema)
        await rewrite_column(db, names["Flows"], "OriginSource", lambda v: previous_names.origin_source(previous_names.source(v)),
                             ("qcli/%", "@qodalis/cli-server%", "qodalis-cli-server%", "Qodalis.Cli%", "embedded.qodalis.cli%"), schema)
        await rewrite_stored_documents(db, names["Flows"], ["DraftJson", "RunnersJson"], schema)
        await rewrite_stored_documents(db, names["FlowVersions"], ["DefinitionJson"], schema)
        await rewrite_stored_documents(db, names["FlowActions"], ["DefinitionJson"], schema)
        await rewrite_event_types(db, names["FlowEventWaits"], "Type", schema)

    return upgrade


def flows_migrations(names: dict[str, str], schema: Optional[str] = None) -> CodeSource:
    """The plugin's tables as migrations (source ``qd-flows``, migration ``1``)."""

    async def up(db: QdSqlSession) -> None:
        d = db.dialect
        t = _TYPES[d]

        def q(name: str) -> str:
            return quote_ident(d, name)

        def qt(base: str) -> str:
            return quote_table(d, names[base], schema)

        def col(name: str, kind: str, null: bool = False) -> str:
            return f"{q(name)} {t[kind]} {'NULL' if null else 'NOT NULL'}"

        def index(base: str, name: str, columns: list[str]) -> str:
            return f"CREATE INDEX {q('IX_' + names[base] + '_' + name)} ON {qt(base)} ({', '.join(q(c) for c in columns)})"

        def unique(base: str, name: str, column: str, not_null: bool = False) -> str:
            where = f" WHERE {q(column)} IS NOT NULL" if not_null and d != "mysql" else ""
            return f"CREATE UNIQUE INDEX {q('UX_' + names[base] + '_' + name)} ON {qt(base)} ({q(column)}){where}"

        async def create(base: str, columns: list[str], key: list[str], indexes: Optional[list[str]] = None) -> None:
            if await table_exists(db, names[base], schema):
                return
            pk = f"CONSTRAINT {q('PK_' + names[base])} PRIMARY KEY ({', '.join(q(k) for k in key)})"
            await db.exec(f"CREATE TABLE {qt(base)} ({', '.join(columns + [pk])})")
            for statement in indexes or []:
                await db.exec(statement)

        await create("Flows", [
            col("Id", "key"), col("Name", "short"), col("Title", "title"), col("Description", "long"), col("Enabled", "int"), col("DraftJson", "long"), col("DraftRevision", "int"),
            col("PublishedVersion", "int", True), col("DraftChanged", "int"), col("TriggerType", "key"), col("TriggerEvent", "short", True), col("TriggerCron", "short", True),
            col("TriggerTimeZone", "short", True), col("TriggerFilter", "long", True), col("MaxConcurrentRuns", "int"), col("Overlap", "key"), col("MaxQueued", "int"),
            col("Origin", "key"), col("OriginSource", "short", True), col("OriginDetail", "title", True), col("ContentHash", "key", True), col("Missing", "int"), col("EnabledBySource", "int"),
            col("LastRunId", "key", True), col("LastRunStatus", "key", True), col("LastRunAt", "time", True),
            col("CreatedAt", "time"), col("CreatedBy", "short", True), col("UpdatedAt", "time"), col("UpdatedBy", "short", True),
        ], ["Id"], [unique("Flows", "Name", "Name")])
        await create("FlowVersions", [col("FlowId", "key"), col("Version", "int"), col("DefinitionJson", "long"), col("Note", "title", True), col("PublishedAt", "time"), col("PublishedBy", "short", True)],
                     ["FlowId", "Version"])
        await create("FlowRuns", [
            col("Id", "key"), col("FlowId", "key"), col("FlowName", "short"), col("FlowVersion", "int"), col("Status", "key"), col("TriggerJson", "long"), col("InputJson", "long"), col("StateJson", "long"),
            col("OutputJson", "long", True), col("ErrorJson", "long", True), col("DraftDefinitionJson", "long", True), col("CorrelationId", "short"), col("Hops", "int"), col("DedupKey", "short", True),
            col("CancelRequested", "int"), col("StartedBy", "title", True), col("CreatedAt", "time"), col("StartedAt", "time", True), col("CompletedAt", "time", True), col("WakeAt", "time", True),
            col("ClaimToken", "key", True), col("LeaseUntil", "time", True),
        ], ["Id"], [
            unique("FlowRuns", "DedupKey", "DedupKey", True), index("FlowRuns", "Status_WakeAt", ["Status", "WakeAt"]), index("FlowRuns", "Status_CreatedAt", ["Status", "CreatedAt"]),
            index("FlowRuns", "Status_FlowId", ["Status", "FlowId"]), index("FlowRuns", "FlowId_CreatedAt", ["FlowId", "CreatedAt"]), index("FlowRuns", "CompletedAt", ["CompletedAt"]),
            index("FlowRuns", "CreatedAt", ["CreatedAt"]),
        ])
        await create("FlowRunSteps", [
            col("RunId", "key"), col("Seq", "int"), col("NodeId", "key"), col("Type", "short"), col("Status", "key"), col("Visit", "int"), col("Attempt", "int"), col("Port", "short", True),
            col("InputJson", "long", True), col("OutputJson", "long", True), col("ErrorJson", "long", True), col("StartedAt", "time"), col("CompletedAt", "time", True),
        ], ["RunId", "Seq"])

    async def down(db: QdSqlSession) -> None:
        for base in reversed(FLOWS_TABLES):
            if await table_exists(db, names[base], schema):
                await db.exec(f"DROP TABLE {quote_table(db.dialect, names[base], schema)}")

    async def up_actions(db: QdSqlSession) -> None:
        d = db.dialect
        t = _TYPES[d]
        q = lambda name: quote_ident(d, name)  # noqa: E731
        table = names["FlowActions"]
        if await table_exists(db, table, schema):
            return
        qt = quote_table(d, table, schema)
        col = lambda name, kind, null=False: f"{q(name)} {t[kind]} {'NULL' if null else 'NOT NULL'}"  # noqa: E731
        columns = [col("Id", "key"), col("Name", "short"), col("Title", "title"), col("GroupName", "short"), col("DefinitionJson", "long"), col("Revision", "int"), col("CreatedAt", "time"),
                   col("CreatedBy", "short", True), col("UpdatedAt", "time"), col("UpdatedBy", "short", True), f"CONSTRAINT {q('PK_' + table)} PRIMARY KEY ({q('Id')})"]
        await db.exec(f"CREATE TABLE {qt} ({', '.join(columns)})")
        await db.exec(f"CREATE UNIQUE INDEX {q('UX_' + table + '_Name')} ON {qt} ({q('Name')})")

    async def down_actions(db: QdSqlSession) -> None:
        if await table_exists(db, names["FlowActions"], schema):
            await db.exec(f"DROP TABLE {quote_table(db.dialect, names['FlowActions'], schema)}")

    async def up_tasks(db: QdSqlSession) -> None:
        d = db.dialect
        t = _TYPES[d]
        q = lambda name: quote_ident(d, name)  # noqa: E731
        qt = lambda table: quote_table(d, table, schema)  # noqa: E731
        col = lambda name, kind, null=False: f"{q(name)} {t[kind]} {'NULL' if null else 'NOT NULL'}"  # noqa: E731
        table = names["FlowTasks"]
        if not await table_exists(db, table, schema):
            columns = [col("Id", "key"), col("RunId", "key"), col("FlowId", "key"), col("FlowName", "short"), col("NodeId", "key"), col("Visit", "int"), col("Title", "title"),
                       col("Description", "long", True), col("FormJson", "long", True), col("OutcomesJson", "long"), col("ActorsJson", "long"), col("Status", "key"), col("ClaimedBy", "short", True),
                       col("ClaimedByName", "short", True), col("ClaimedAt", "time", True), col("CompletedBy", "short", True), col("CompletedByName", "short", True), col("CompletedAt", "time", True),
                       col("Outcome", "short", True), col("ValuesJson", "long", True), col("Comment", "long", True), col("DueAt", "time", True), col("RemindAt", "time", True), col("CreatedAt", "time"),
                       f"CONSTRAINT {q('PK_' + table)} PRIMARY KEY ({q('Id')})"]
            await db.exec(f"CREATE TABLE {qt(table)} ({', '.join(columns)})")
            await db.exec(f"CREATE UNIQUE INDEX {q('UX_' + table + '_Visit')} ON {qt(table)} ({q('RunId')}, {q('NodeId')}, {q('Visit')})")
            await db.exec(f"CREATE INDEX {q('IX_' + table + '_Status_DueAt')} ON {qt(table)} ({q('Status')}, {q('DueAt')})")
            await db.exec(f"CREATE INDEX {q('IX_' + table + '_Status_CreatedAt')} ON {qt(table)} ({q('Status')}, {q('CreatedAt')})")
            await db.exec(f"CREATE INDEX {q('IX_' + table + '_RunId')} ON {qt(table)} ({q('RunId')})")
            await db.exec(f"CREATE INDEX {q('IX_' + table + '_ClaimedBy')} ON {qt(table)} ({q('ClaimedBy')})")
        actors = names["FlowTaskActors"]
        if not await table_exists(db, actors, schema):
            pk_actors = f"CONSTRAINT {q('PK_' + actors)} PRIMARY KEY ({q('TaskId')}, {q('Kind')}, {q('Value')})"
            await db.exec(f"CREATE TABLE {qt(actors)} ({', '.join([col('TaskId', 'key'), col('Kind', 'key'), col('Value', 'short'), pk_actors])})")
            await db.exec(f"CREATE INDEX {q('IX_' + actors + '_Kind_Value')} ON {qt(actors)} ({q('Kind')}, {q('Value')})")

    async def down_tasks(db: QdSqlSession) -> None:
        for base in ("FlowTaskActors", "FlowTasks"):
            if await table_exists(db, names[base], schema):
                await db.exec(f"DROP TABLE {quote_table(db.dialect, names[base], schema)}")

    async def up_runners(db: QdSqlSession) -> None:
        d = db.dialect
        await db.exec(f"ALTER TABLE {quote_table(d, names['Flows'], schema)} ADD {'' if d == 'mssql' else 'COLUMN '}{quote_ident(d, 'RunnersJson')} {_TYPES[d]['long']} NULL")

    async def down_runners(db: QdSqlSession) -> None:
        d = db.dialect
        await db.exec(f"ALTER TABLE {quote_table(d, names['Flows'], schema)} DROP COLUMN {quote_ident(d, 'RunnersJson')}")

    async def up_hooks(db: QdSqlSession) -> None:
        d = db.dialect
        t = _TYPES[d]
        q = lambda name: quote_ident(d, name)  # noqa: E731
        table = names["FlowHooks"]
        if await table_exists(db, table, schema):
            return
        qt = quote_table(d, table, schema)
        await db.exec(f"CREATE TABLE {qt} ({q('Token')} {t['key']} NOT NULL, {q('FlowId')} {t['key']} NOT NULL, {q('CreatedAt')} {t['time']} NOT NULL, CONSTRAINT {q('PK_' + table)} PRIMARY KEY ({q('Token')}))")
        await db.exec(f"CREATE UNIQUE INDEX {q('UX_' + table + '_FlowId')} ON {qt} ({q('FlowId')})")

    async def down_hooks(db: QdSqlSession) -> None:
        if await table_exists(db, names["FlowHooks"], schema):
            await db.exec(f"DROP TABLE {quote_table(db.dialect, names['FlowHooks'], schema)}")

    async def up_pending(db: QdSqlSession) -> None:
        d = db.dialect
        await db.exec(f"ALTER TABLE {quote_table(d, names['FlowRuns'], schema)} ADD {'' if d == 'mssql' else 'COLUMN '}{quote_ident(d, 'PendingJson')} {_TYPES[d]['long']} NULL")

    async def down_pending(db: QdSqlSession) -> None:
        d = db.dialect
        await db.exec(f"ALTER TABLE {quote_table(d, names['FlowRuns'], schema)} DROP COLUMN {quote_ident(d, 'PendingJson')}")

    async def add_columns(db: QdSqlSession, columns: list[tuple[str, str, str]]) -> None:
        d = db.dialect
        for table, name, type_ in columns:
            if await column_exists(db, names[table], name, schema):
                continue
            await db.exec(f"ALTER TABLE {quote_table(d, names[table], schema)} ADD {'' if d == 'mssql' else 'COLUMN '}{quote_ident(d, name)} {type_} NULL")

    async def drop_columns(db: QdSqlSession, columns: list[tuple[str, str]]) -> None:
        d = db.dialect
        for table, name in columns:
            if not await column_exists(db, names[table], name, schema):
                continue
            await db.exec(f"ALTER TABLE {quote_table(d, names[table], schema)} DROP COLUMN {quote_ident(d, name)}")

    # Migrations 7, 8, 10 and 9 are the ones the Node server has under these ids, so a database two servers share is migrated once
    async def up_waiting(db: QdSqlSession) -> None:
        t = _TYPES[db.dialect]
        await add_columns(db, [("FlowRuns", "Debug", t["int"]), ("FlowRuns", "WaitKind", t["key"]), ("FlowRuns", "WaitNodeId", t["key"]), ("FlowRuns", "WaitSince", t["time"]),
                               ("FlowRunSteps", "TraceJson", t["long"])])

    async def down_waiting(db: QdSqlSession) -> None:
        await drop_columns(db, [("FlowRuns", "Debug"), ("FlowRuns", "WaitKind"), ("FlowRuns", "WaitNodeId"), ("FlowRuns", "WaitSince"), ("FlowRunSteps", "TraceJson")])

    async def up_wait_text(db: QdSqlSession) -> None:
        t = _TYPES[db.dialect]
        await add_columns(db, [("FlowRuns", "WaitRef", t["short"]), ("FlowRuns", "WaitDetail", t["title"])])

    async def down_wait_text(db: QdSqlSession) -> None:
        await drop_columns(db, [("FlowRuns", "WaitRef"), ("FlowRuns", "WaitDetail")])

    async def up_wait_data(db: QdSqlSession) -> None:
        await add_columns(db, [("FlowRuns", "WaitDataJson", _TYPES[db.dialect]["long"])])

    async def down_wait_data(db: QdSqlSession) -> None:
        await drop_columns(db, [("FlowRuns", "WaitDataJson")])

    async def up_event_waits(db: QdSqlSession) -> None:
        d = db.dialect
        t = _TYPES[d]
        q = lambda name: quote_ident(d, name)  # noqa: E731
        table = names["FlowEventWaits"]
        if await table_exists(db, table, schema):
            return
        qt = quote_table(d, table, schema)
        await db.exec(f"CREATE TABLE {qt} ({q('Id')} {t['key']} NOT NULL, {q('RunId')} {t['key']} NOT NULL, {q('StepId')} {t['key']} NOT NULL, {q('TokenId')} {t['key']} NOT NULL, {q('Type')} {t['short']} NOT NULL, {q('MatchJson')} {t['long']} NOT NULL, {q('CreatedAt')} {t['time']} NOT NULL, CONSTRAINT {q('PK_' + table)} PRIMARY KEY ({q('Id')}))")
        await db.exec(f"CREATE INDEX {q('IX_' + table + '_Type')} ON {qt} ({q('Type')})")
        await db.exec(f"CREATE INDEX {q('IX_' + table + '_RunId')} ON {qt} ({q('RunId')})")

    async def down_event_waits(db: QdSqlSession) -> None:
        if await table_exists(db, names["FlowEventWaits"], schema):
            await db.exec(f"DROP TABLE {quote_table(db.dialect, names['FlowEventWaits'], schema)}")

    # Migration 11 is the one the Node server has under this id
    async def up_trigger_error(db: QdSqlSession) -> None:
        await add_columns(db, [("Flows", "LastTriggerErrorJson", _TYPES[db.dialect]["long"])])

    async def down_trigger_error(db: QdSqlSession) -> None:
        await drop_columns(db, [("Flows", "LastTriggerErrorJson")])

    async def up_scope(db: QdSqlSession) -> None:
        d = db.dialect
        await add_columns(db, [("Flows", "ScopePlugin", _TYPES[d]["short"]), ("Flows", "ScopeId", _TYPES[d]["short"])])
        index = quote_ident(d, f"IX_{names['Flows']}_Scope")
        if await index_exists(db, names["Flows"], f"IX_{names['Flows']}_Scope", schema):
            return
        await db.exec(f"CREATE INDEX {index} ON {quote_table(d, names['Flows'], schema)} ({quote_ident(d, 'ScopePlugin')}, {quote_ident(d, 'ScopeId')})")

    async def down_scope(db: QdSqlSession) -> None:
        d = db.dialect
        on = f" ON {quote_table(d, names['Flows'], schema)}" if d in ("mysql", "mssql") else ""
        scope_index = quote_ident(d, f"IX_{names['Flows']}_Scope")
        if await index_exists(db, names["Flows"], f"IX_{names['Flows']}_Scope", schema):
            await db.exec(f"DROP INDEX {scope_index}{on}")
        await drop_columns(db, [("Flows", "ScopeId"), ("Flows", "ScopePlugin")])

    # Migration 13 is the one the Node server has under this id
    async def up_recipe(db: QdSqlSession) -> None:
        await add_columns(db, [("Flows", "RecipeJson", _TYPES[db.dialect]["long"])])

    async def down_recipe(db: QdSqlSession) -> None:
        await drop_columns(db, [("Flows", "RecipeJson")])

    return code_source(FLOWS_MIGRATION_SOURCE, [
        QdMigration(id="1", name="flows tables", up=up, down=down), QdMigration(id="2", name="custom actions", up=up_actions, down=down_actions),
        QdMigration(id="3", name="tasks for people", up=up_tasks, down=down_tasks), QdMigration(id="4", name="who may start a flow", up=up_runners, down=down_runners),
        QdMigration(id="5", name="webhook tokens", up=up_hooks, down=down_hooks),
        QdMigration(id="6", name="signals that came before their step parked", up=up_pending, down=down_pending),
        QdMigration(id="7", name="why a run waits, and debug runs", up=up_waiting, down=down_waiting),
        QdMigration(id="8", name="what a waiting run waits for, kept for the list", up=up_wait_text, down=down_wait_text),
        QdMigration(id="9", name="runs waiting for an event", up=up_event_waits, down=down_event_waits),
        QdMigration(id="10", name="the facts of a wait as data", up=up_wait_data, down=down_wait_data),
        QdMigration(id="11", name="the last trigger error of a flow", up=up_trigger_error, down=down_trigger_error),
        QdMigration(id="12", name="the scope of a flow (what it belongs to)", up=up_scope, down=down_scope),
        QdMigration(id="13", name="what a plugin made a flow from (recipe)", up=up_recipe, down=down_recipe)]).owning(names.values(), _upgrade_names(names, schema))


# -- value helpers ---------------------------------------------------------------------------------------------------------

def _str(v: Any) -> Optional[str]:
    return None if v is None else str(v)


def _num(v: Any) -> int:
    try:
        return int(v or 0)
    except (TypeError, ValueError):
        return 0


def _flag(v: Any) -> bool:
    return v is True or _num(v) == 1


def _bit(v: Any) -> int:
    return 1 if v else 0


def _iso(v: Any) -> Optional[str]:
    return None if v is None else v.isoformat() if hasattr(v, "isoformat") else str(v)


def _json(v: Any, fallback: Any) -> Any:
    try:
        return fallback if v is None else json.loads(str(v))
    except ValueError:
        return fallback


def _dump(v: Any) -> str:
    return json.dumps(v, ensure_ascii=False)


def _dump_or_none(v: Any) -> Optional[str]:
    return None if v is None else _dump(v)


def _marks(n: int) -> str:
    return ", ".join("?" for _ in range(n))


def _like(text: str) -> str:
    """A ``LIKE`` pattern for a substring (escape character ``!``, the same in every dialect)."""
    return "%" + text.replace("!", "!!").replace("%", "!%").replace("_", "!_").replace("[", "![") + "%"


def _paging(dialect: str, paging: Optional[PageRequest]) -> tuple[str, list[int]]:
    paging = paging or PageRequest()
    if dialect == "mssql":
        return " OFFSET ? ROWS FETCH NEXT ? ROWS ONLY", [paging.skip, paging.size]
    return " LIMIT ? OFFSET ?", [paging.size, paging.skip]


def _epoch_ms(iso: str) -> float:
    return datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp() * 1000


def _lock(dialect: str) -> tuple[str, str]:
    """A row lock for a statement that reads before it writes (the other dialects serialize or lock on write): ``(hint, suffix)``."""
    return (" WITH (UPDLOCK, HOLDLOCK)" if dialect == "mssql" else "", " FOR UPDATE" if dialect in ("postgres", "mysql") else "")


Quote = Callable[[str], str]
Table = Callable[[str], str]


def _step_row(r: dict[str, Any]) -> Record:
    return {
        "runId": str(r["RunId"]), "seq": _num(r["Seq"]), "nodeId": str(r["NodeId"]), "type": str(r["Type"]), "status": str(r["Status"]), "visit": _num(r["Visit"]),
        "attempt": _num(r["Attempt"]), "port": _str(r.get("Port")), "input": _json(r.get("InputJson"), None), "output": _json(r.get("OutputJson"), None),
        "error": _json(r.get("ErrorJson"), None), "startedAt": _iso(r.get("StartedAt")) or "", "completedAt": _iso(r.get("CompletedAt")),
        "trace": _json(r.get("TraceJson"), None),
    }


class SqlFlowsStore(FlowsStore):
    """:meth:`ready` applies the migration source ``qd-flows`` (or let the databases plugin apply it: ``store.migration_source``)."""

    kind = "sql"

    def __init__(self, connection: QdSqlConnection, table_prefix: Optional[str] = None, schema: Optional[str] = None,
                 tables: Optional[dict[str, str]] = None, runner: Optional[QdMigrationRunner] = None) -> None:
        self.connection = connection
        self.schema = schema
        self.names = table_names(table_prefix, schema, tables)
        self.migration_source = flows_migrations(self.names, schema)
        self._runner = runner
        self._table_prefix = table_prefix
        self._ready = False
        self._lock: Optional[asyncio.Lock] = None

    async def ready(self) -> None:
        if self._ready:
            return
        if self._lock is None:
            self._lock = asyncio.Lock()
        async with self._lock:
            if self._ready:
                return
            if self._runner is None:
                runner = QdMigrationRunner("flows", QdMigrationDatabaseOptions(self.connection, table_prefix=self._table_prefix, schema=self.schema))
            else:
                runner = QdMigrationRunner(self._runner.name, self._runner.options)
            runner.add_source(self.migration_source)
            run = await runner.up(QdMigrationRunOptions(trigger="startup", wait=True))
            if getattr(run, "status", None) == "failed":
                raise RuntimeError(f"flows schema: {getattr(run, 'error', '')}")
            self._ready = True

    async def close(self) -> None:
        return None

    async def _run(self, fn: Callable[..., Any]) -> Any:
        await self.ready()
        async with self.connection.session() as db:
            return await fn(db, lambda b, d=db.dialect: quote_table(d, self.names[b], self.schema), lambda n, d=db.dialect: quote_ident(d, n))

    async def _tx(self, fn: Callable[..., Any]) -> Any:
        async def inner(db: QdSqlSession, t: Table, q: Quote) -> Any:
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

        return await self._run(inner)

    @staticmethod
    def _cols(q: Quote, names: tuple[str, ...] | list[str]) -> str:
        return ", ".join(q(n) for n in names)

    # -- tasks for people -------------------------------------------------------------------------------------------------

    @staticmethod
    def _task(r: Record) -> Record:
        def who(i: Any, n: Any) -> Optional[Record]:
            return None if i is None else {"id": str(i), "name": str(n if n is not None else i)}

        return {"id": str(r["Id"]), "runId": str(r["RunId"]), "flowId": str(r["FlowId"]), "flowName": str(r["FlowName"]), "nodeId": str(r["NodeId"]), "visit": _num(r["Visit"]),
                "title": str(r["Title"]), "description": _str(r.get("Description")), "form": _json(r.get("FormJson"), []), "outcomes": _json(r.get("OutcomesJson"), []),
                "actors": _json(r.get("ActorsJson"), {}), "status": str(r["Status"]), "claimedBy": who(r.get("ClaimedBy"), r.get("ClaimedByName")), "claimedAt": _str(r.get("ClaimedAt")),
                "completedBy": who(r.get("CompletedBy"), r.get("CompletedByName")), "completedAt": _str(r.get("CompletedAt")), "outcome": _str(r.get("Outcome")),
                "values": _json(r.get("ValuesJson"), None), "comment": _str(r.get("Comment")), "dueAt": _str(r.get("DueAt")), "remindAt": _str(r.get("RemindAt")), "createdAt": str(r["CreatedAt"])}

    @staticmethod
    async def _write_actors(db: QdSqlSession, t: Table, qi: Quote, task_id: str, actors: Record) -> None:
        await db.query(f"DELETE FROM {t('FlowTaskActors')} WHERE {qi('TaskId')} = ?", [task_id])
        for k in actor_keys(actors):
            await db.query(f"INSERT INTO {t('FlowTaskActors')} ({qi('TaskId')}, {qi('Kind')}, {qi('Value')}) VALUES (?, ?, ?)", [task_id, k["kind"], k["value"]])

    async def insert_task(self, task: Record) -> bool:
        async def go(db: QdSqlSession, t: Table, qi: Quote) -> bool:
            if await db.query(f"SELECT {qi('Id')} FROM {t('FlowTasks')} WHERE {qi('RunId')} = ? AND {qi('NodeId')} = ? AND {qi('Visit')} = ?", [task["runId"], task["nodeId"], task["visit"]]):
                return False
            # A task made for a run that ended meanwhile is closed at once (the run is read under its lock, so the end cannot slip between)
            hint, suffix = _lock(db.dialect)
            owner = await db.query(f"SELECT {qi('Status')} FROM {t('FlowRuns')}{hint} WHERE {qi('Id')} = ?{suffix}", [task["runId"]])
            row = {**task, "status": "cancelled", "completedAt": task["createdAt"], "remindAt": None} if owner and str(owner[0]["Status"]) in FINISHED_RUN_STATUSES else task
            cols = ["Id", "RunId", "FlowId", "FlowName", "NodeId", "Visit", "Title", "Description", "FormJson", "OutcomesJson", "ActorsJson", "Status", "DueAt", "RemindAt", "CreatedAt"]
            await db.query(f"INSERT INTO {t('FlowTasks')} ({self._cols(qi, cols)}) VALUES ({_marks(len(cols))})",
                           [row["id"], row["runId"], row["flowId"], row["flowName"], row["nodeId"], row["visit"], row["title"], row["description"], _dump(row["form"]),
                            _dump(row["outcomes"]), _dump(row["actors"]), row["status"], row["dueAt"], row["remindAt"], row["createdAt"]])
            if row["status"] != "open":
                await db.query(f"UPDATE {t('FlowTasks')} SET {qi('CompletedAt')} = ? WHERE {qi('Id')} = ?", [row["completedAt"], row["id"]])
            await self._write_actors(db, t, qi, row["id"], row["actors"])
            return True

        try:
            return await self._tx(go)
        except Exception as err:  # noqa: BLE001
            if is_unique_violation(err):
                return False
            raise

    async def get_task(self, task_id: str) -> Optional[Record]:
        async def go(db: QdSqlSession, t: Table, qi: Quote) -> Optional[Record]:
            rows = await db.query(f"SELECT * FROM {t('FlowTasks')} WHERE {qi('Id')} = ?", [task_id])
            return self._task(rows[0]) if rows else None

        return await self._run(go)

    async def get_task_by_visit(self, run_id: str, node_id: str, visit: int) -> Optional[Record]:
        async def go(db: QdSqlSession, t: Table, qi: Quote) -> Optional[Record]:
            rows = await db.query(f"SELECT * FROM {t('FlowTasks')} WHERE {qi('RunId')} = ? AND {qi('NodeId')} = ? AND {qi('Visit')} = ?", [run_id, node_id, visit])
            return self._task(rows[0]) if rows else None

        return await self._run(go)

    @staticmethod
    def _task_where(qi: Quote, t: Table, status: Optional[list[str]], flow: Optional[str], mine: Optional[Record], run: Optional[str] = None, now: Optional[str] = None) -> tuple[str, list[Any]]:
        where: list[str] = []
        params: list[Any] = []
        if status and not now:
            where.append(f"{qi('Status')} IN ({_marks(len(status))})")
            params += status
        elif status:
            # Reads never write: an open task past its due time is ``expired`` here, one statement, served by (Status, DueAt)
            parts: list[str] = []
            for s in status:
                if s == "open":
                    parts.append(f"({qi('Status')} = 'open' AND ({qi('DueAt')} IS NULL OR {qi('DueAt')} > ?))")
                    params.append(now)
                elif s == "expired":
                    parts.append(f"({qi('Status')} = 'expired' OR ({qi('Status')} = 'open' AND {qi('DueAt')} <= ?))")
                    params.append(now)
                else:
                    parts.append(f"{qi('Status')} = ?")
                    params.append(s)
            where.append(f"({' OR '.join(parts)})")
        if flow:
            where.append(f"({qi('FlowId')} = ? OR {qi('FlowName')} = ?)")
            params += [flow, flow]
        if run:
            where.append(f"{qi('RunId')} = ?")
            params.append(run)
        if mine:
            tests = [f"({qi('Kind')} = ? AND {qi('Value')} = ?)" for _ in mine["keys"]]
            named = f"{qi('Id')} IN (SELECT {qi('TaskId')} FROM {t('FlowTaskActors')} WHERE {' OR '.join(tests)}) OR " if tests else ""
            where.append(f"({named}{qi('ClaimedBy')} = ?)")
            params += [v for k in mine["keys"] for v in (k["kind"], k["value"])] + [mine["userId"]]
        return (f" WHERE {' AND '.join(where)}" if where else ""), params

    async def list_tasks(self, status=None, flow=None, run=None, mine=None, paging=None, now=None) -> dict[str, Any]:
        statuses = None if status is None else list(status) if isinstance(status, (list, tuple)) else [status]

        async def go(db: QdSqlSession, t: Table, qi: Quote) -> dict[str, Any]:
            clause, params = self._task_where(qi, t, statuses, flow, mine, run, now)
            total = _num((await db.query(f"SELECT COUNT(*) AS {qi('N')} FROM {t('FlowTasks')}{clause}", params))[0]["N"])
            sql, extra = _paging(db.dialect, paging)
            rows = await db.query(f"SELECT * FROM {t('FlowTasks')}{clause} ORDER BY {qi('CreatedAt')} DESC, {qi('Id')} DESC{sql}", [*params, *extra])
            return {"items": [self._as_read(self._task(r), now) for r in rows], "total": total}

        return await self._run(go)

    @staticmethod
    def _as_read(task: Record, now: Optional[str]) -> Record:
        """An open task past its due time reads as ``expired`` (the transition itself is written by the sweep or an action)."""
        return {**task, "status": "expired"} if now and task["status"] == "open" and task.get("dueAt") and task["dueAt"] <= now else task

    async def count_tasks(self, mine: Record, now=None) -> Record:
        async def go(db: QdSqlSession, t: Table, qi: Quote) -> Record:
            clause, params = self._task_where(qi, t, ["open"], None, mine, None, now)
            row = (await db.query(f"SELECT COUNT(*) AS {qi('N')}, SUM(CASE WHEN {qi('ClaimedBy')} = ? THEN 1 ELSE 0 END) AS {qi('C')}, "
                f"SUM(CASE WHEN {qi('ClaimedBy')} IS NOT NULL AND {qi('ClaimedBy')} <> ? THEN 1 ELSE 0 END) AS {qi('O')} FROM {t('FlowTasks')}{clause}", [mine["userId"], mine["userId"], *params]))[0]
            return {"open": _num(row["N"]), "claimedByMe": _num(row["C"]), "claimedByOthers": _num(row["O"])}

        return await self._run(go)

    async def open_task_permissions(self) -> list[str]:
        async def go(db: QdSqlSession, t: Table, qi: Quote) -> list[str]:
            rows = await db.query(f"SELECT DISTINCT a.{qi('Value')} AS {qi('V')} FROM {t('FlowTaskActors')} a WHERE a.{qi('Kind')} = 'permission'")
            return [str(r["V"]) for r in rows]

        return await self._run(go)

    async def _change_open_task(self, task_id: str, allow: Callable[[Record], bool], change: Callable[..., Any]) -> bool:
        async def go(db: QdSqlSession, t: Table, qi: Quote) -> bool:
            hint, suffix = _lock(db.dialect)
            rows = await db.query(f"SELECT {qi('Status')}, {qi('ClaimedBy')} FROM {t('FlowTasks')}{hint} WHERE {qi('Id')} = ?{suffix}", [task_id])
            if not rows or rows[0]["Status"] != "open" or not allow(rows[0]):
                return False
            await change(db, t, qi)
            return True

        return await self._tx(go)

    async def claim_task(self, task_id: str, by: Record, at: str) -> bool:
        async def change(db: QdSqlSession, t: Table, qi: Quote) -> None:
            await db.query(f"UPDATE {t('FlowTasks')} SET {qi('ClaimedBy')} = ?, {qi('ClaimedByName')} = ?, {qi('ClaimedAt')} = ? WHERE {qi('Id')} = ?", [by["id"], by["name"], at, task_id])

        return await self._change_open_task(task_id, lambda r: r["ClaimedBy"] is None or r["ClaimedBy"] == by["id"], change)

    async def release_task(self, task_id: str, by_id: Optional[str]) -> bool:
        async def change(db: QdSqlSession, t: Table, qi: Quote) -> None:
            await db.query(f"UPDATE {t('FlowTasks')} SET {qi('ClaimedBy')} = NULL, {qi('ClaimedByName')} = NULL, {qi('ClaimedAt')} = NULL WHERE {qi('Id')} = ?", [task_id])

        return await self._change_open_task(task_id, lambda r: r["ClaimedBy"] is not None and (by_id is None or r["ClaimedBy"] == by_id), change)

    async def complete_task(self, task_id: str, by: Record, done: Record, at: str) -> bool:
        async def change(db: QdSqlSession, t: Table, qi: Quote) -> None:
            await db.query(f"UPDATE {t('FlowTasks')} SET {qi('Status')} = 'completed', {qi('CompletedBy')} = ?, {qi('CompletedByName')} = ?, {qi('CompletedAt')} = ?, {qi('Outcome')} = ?, "
                           f"{qi('ValuesJson')} = ?, {qi('Comment')} = ?, {qi('RemindAt')} = NULL WHERE {qi('Id')} = ?",
                           [by["id"], by["name"], at, done["outcome"], _dump_or_none(done.get("values")), done.get("comment"), task_id])

        return await self._change_open_task(task_id, lambda r: r["ClaimedBy"] is None or r["ClaimedBy"] == by["id"], change)

    async def close_task(self, task_id: str, status: str, at: str) -> bool:
        async def change(db: QdSqlSession, t: Table, qi: Quote) -> None:
            await db.query(f"UPDATE {t('FlowTasks')} SET {qi('Status')} = ?, {qi('CompletedAt')} = ?, {qi('RemindAt')} = NULL WHERE {qi('Id')} = ?", [status, at, task_id])

        return await self._change_open_task(task_id, lambda _r: True, change)

    async def close_tasks_of_run(self, run_id: str, at: str) -> list[Record]:
        async def go(db: QdSqlSession, t: Table, qi: Quote) -> list[Record]:
            # Read under a lock, so a task answered meanwhile is not reported as closed by the run's end
            hint, suffix = _lock(db.dialect)
            rows = await db.query(f"SELECT * FROM {t('FlowTasks')}{hint} WHERE {qi('RunId')} = ? AND {qi('Status')} = 'open'{suffix}", [run_id])
            if not rows:
                return []
            await db.query(f"UPDATE {t('FlowTasks')} SET {qi('Status')} = 'cancelled', {qi('CompletedAt')} = ?, {qi('RemindAt')} = NULL WHERE {qi('RunId')} = ? AND {qi('Status')} = 'open'", [at, run_id])
            return [{**self._task(r), "status": "cancelled", "completedAt": at, "remindAt": None} for r in rows]

        return await self._tx(go)

    async def reassign_task(self, task_id: str, actors: Record) -> bool:
        async def change(db: QdSqlSession, t: Table, qi: Quote) -> None:
            await db.query(f"UPDATE {t('FlowTasks')} SET {qi('ActorsJson')} = ?, {qi('ClaimedBy')} = NULL, {qi('ClaimedByName')} = NULL, {qi('ClaimedAt')} = NULL WHERE {qi('Id')} = ?", [_dump(actors), task_id])
            await self._write_actors(db, t, qi, task_id, actors)

        return await self._change_open_task(task_id, lambda _r: True, change)

    async def due_tasks(self, now: str, limit: int) -> list[Record]:
        async def go(db: QdSqlSession, t: Table, qi: Quote) -> list[Record]:
            sql, extra = _paging(db.dialect, PageRequest(1, limit, 0))
            rows = await db.query(f"SELECT * FROM {t('FlowTasks')} WHERE {qi('Status')} = 'open' AND {qi('DueAt')} <= ? ORDER BY {qi('DueAt')}{sql}", [now, *extra])
            return [self._task(r) for r in rows]

        return await self._run(go)

    async def remindable_tasks(self, now: str, limit: int) -> list[Record]:
        async def go(db: QdSqlSession, t: Table, qi: Quote) -> list[Record]:
            sql, extra = _paging(db.dialect, PageRequest(1, limit, 0))
            rows = await db.query(f"SELECT * FROM {t('FlowTasks')} WHERE {qi('Status')} = 'open' AND {qi('RemindAt')} <= ? ORDER BY {qi('RemindAt')}{sql}", [now, *extra])
            return [self._task(r) for r in rows]

        return await self._run(go)

    async def clear_remind(self, task_id: str) -> None:
        async def go(db: QdSqlSession, t: Table, qi: Quote) -> None:
            await db.query(f"UPDATE {t('FlowTasks')} SET {qi('RemindAt')} = NULL WHERE {qi('Id')} = ?", [task_id])

        await self._run(go)

    async def signal_run(self, run_id: str, node_id: str, visit: int, result: Record, wake_at: str) -> str:
        async def go(db: QdSqlSession, t: Table, qi: Quote) -> str:
            hint, suffix = _lock(db.dialect)
            rows = await db.query(f"SELECT {qi('Status')}, {qi('StateJson')}, {qi('PendingJson')} FROM {t('FlowRuns')}{hint} WHERE {qi('Id')} = ?{suffix}", [run_id])
            if not rows or rows[0]["Status"] in FINISHED_RUN_STATUSES:
                return "not_waiting"
            state = _json(rows[0]["StateJson"], {"tokens": [], "vars": {}, "steps": {}, "visits": {}, "stepCount": 0})
            tok = state["tokens"][0] if state["tokens"] else None
            if tok is None or tok["nodeId"] != node_id or tok["visit"] != visit or tok.get("result"):
                return "not_waiting"
            if rows[0]["Status"] == "waiting" and tok.get("signal"):
                tok["result"] = result
                await db.query(f"UPDATE {t('FlowRuns')} SET {qi('StateJson')} = ?, {qi('WakeAt')} = ? WHERE {qi('Id')} = ? AND {qi('Status')} = 'waiting'", [_dump(state), wake_at, run_id])
                return "delivered"
            if tok.get("wait"):
                return "not_waiting"
            # The step made something answerable and has not parked yet: keep the signal for the park (``save_run`` hands it over)
            kept = _json(rows[0]["PendingJson"], [])
            if not any(k["nodeId"] == node_id and k["visit"] == visit for k in kept):
                kept.append({"nodeId": node_id, "visit": visit, "result": result})
            await db.query(f"UPDATE {t('FlowRuns')} SET {qi('PendingJson')} = ? WHERE {qi('Id')} = ?", [_dump(kept), run_id])
            return "recorded"

        return await self._tx(go)

    # -- webhook tokens ---------------------------------------------------------------------------------------------------

    async def flow_of_hook(self, token: str) -> Optional[str]:
        async def go(db: QdSqlSession, t: Table, qi: Quote) -> Optional[str]:
            rows = await db.query(f"SELECT {qi('FlowId')} FROM {t('FlowHooks')} WHERE {qi('Token')} = ?", [token])
            return _str(rows[0]["FlowId"]) if rows else None

        return await self._run(go)

    async def hook_of_flow(self, flow_id: str) -> Optional[str]:
        async def go(db: QdSqlSession, t: Table, qi: Quote) -> Optional[str]:
            rows = await db.query(f"SELECT {qi('Token')} FROM {t('FlowHooks')} WHERE {qi('FlowId')} = ?", [flow_id])
            return _str(rows[0]["Token"]) if rows else None

        return await self._run(go)

    async def set_hook(self, flow_id: str, token: str, at: str) -> bool:
        async def go(db: QdSqlSession, t: Table, qi: Quote) -> bool:
            rows = await db.query(f"SELECT {qi('FlowId')} FROM {t('FlowHooks')} WHERE {qi('Token')} = ?", [token])
            if rows and str(rows[0]["FlowId"]) != flow_id:
                return False
            await db.query(f"DELETE FROM {t('FlowHooks')} WHERE {qi('FlowId')} = ?", [flow_id])
            await db.query(f"INSERT INTO {t('FlowHooks')} ({qi('Token')}, {qi('FlowId')}, {qi('CreatedAt')}) VALUES (?, ?, ?)", [token, flow_id, at])
            return True

        try:
            return await self._tx(go)
        except Exception as err:  # noqa: BLE001
            if is_unique_violation(err):
                return False
            raise

    # -- custom actions ---------------------------------------------------------------------------------------------------

    @staticmethod
    def _action(r: Record) -> Record:
        return {"id": str(r["Id"]), "name": str(r["Name"]), "title": str(r["Title"]), "group": str(r["GroupName"]),
                "definition": _json(r["DefinitionJson"], {"name": str(r["Name"]), "run": {"type": "command"}}), "revision": _num(r["Revision"]), "createdAt": str(r["CreatedAt"]),
                "createdBy": _str(r["CreatedBy"]), "updatedAt": str(r["UpdatedAt"]), "updatedBy": _str(r["UpdatedBy"])}

    async def list_actions(self, q: Optional[str] = None, paging: Optional[PageRequest] = None) -> dict[str, Any]:
        async def go(db: QdSqlSession, t: Table, qi: Quote) -> dict[str, Any]:
            params: list[Any] = []
            clause = ""
            if q and q.strip():
                like = _like(q.strip().lower())
                clause = f" WHERE (LOWER({qi('Name')}) LIKE ? ESCAPE '!' OR LOWER({qi('Title')}) LIKE ? ESCAPE '!')"
                params += [like, like]
            total = _num((await db.query(f"SELECT COUNT(*) AS {qi('N')} FROM {t('FlowActions')}{clause}", params))[0]["N"])
            sql, extra = _paging(db.dialect, paging)
            rows = await db.query(f"SELECT * FROM {t('FlowActions')}{clause} ORDER BY {qi('Name')}{sql}", [*params, *extra])
            return {"items": [self._action(r) for r in rows], "total": total}

        return await self._run(go)

    async def all_actions(self) -> list[Record]:
        async def go(db: QdSqlSession, t: Table, qi: Quote) -> list[Record]:
            return [self._action(r) for r in await db.query(f"SELECT * FROM {t('FlowActions')} ORDER BY {qi('Name')}")]

        return await self._run(go)

    async def get_action(self, id_or_name: str) -> Optional[Record]:
        async def go(db: QdSqlSession, t: Table, qi: Quote) -> Optional[Record]:
            rows = await db.query(f"SELECT * FROM {t('FlowActions')} WHERE {qi('Id')} = ? OR {qi('Name')} = ?", [id_or_name, id_or_name])
            if not rows:
                return None
            return self._action(next((r for r in rows if r["Id"] == id_or_name), rows[0]))

        return await self._run(go)

    async def insert_action(self, action: Record) -> None:
        async def go(db: QdSqlSession, t: Table, qi: Quote) -> None:
            cols = self._cols(qi, ["Id", "Name", "Title", "GroupName", "DefinitionJson", "Revision", "CreatedAt", "CreatedBy", "UpdatedAt", "UpdatedBy"])
            await db.query(f"INSERT INTO {t('FlowActions')} ({cols}) VALUES ({_marks(10)})", [action["id"], action["name"], action["title"], action["group"], _dump(action["definition"]),
                                                                                         action["revision"], action["createdAt"], action["createdBy"], action["updatedAt"], action["updatedBy"]])

        try:
            await self._run(go)
        except Exception as err:  # noqa: BLE001
            if is_unique_violation(err):
                raise FlowNameTakenError(action["name"]) from None
            raise

    async def update_action(self, action: Record, expected_revision: int) -> bool:
        async def go(db: QdSqlSession, t: Table, qi: Quote) -> bool:
            hint, suffix = _lock(db.dialect)
            rows = await db.query(f"SELECT {qi('Revision')} FROM {t('FlowActions')}{hint} WHERE {qi('Id')} = ?{suffix}", [action["id"]])
            if not rows or _num(rows[0]["Revision"]) != expected_revision:
                return False
            await db.query(f"UPDATE {t('FlowActions')} SET {qi('Title')} = ?, {qi('GroupName')} = ?, {qi('DefinitionJson')} = ?, {qi('Revision')} = ?, {qi('UpdatedAt')} = ?, {qi('UpdatedBy')} = ? "
                           f"WHERE {qi('Id')} = ? AND {qi('Revision')} = ?", [action["title"], action["group"], _dump(action["definition"]), expected_revision + 1, action["updatedAt"], action["updatedBy"],
                                                                              action["id"], expected_revision])
            return True

        return await self._tx(go)

    async def delete_action(self, action_id: str) -> None:
        async def go(db: QdSqlSession, t: Table, qi: Quote) -> None:
            await db.query(f"DELETE FROM {t('FlowActions')} WHERE {qi('Id')} = ?", [action_id])

        await self._run(go)

    async def action_stamp(self) -> dict[str, Any]:
        async def go(db: QdSqlSession, t: Table, qi: Quote) -> dict[str, Any]:
            row = (await db.query(f"SELECT COUNT(*) AS {qi('N')}, MAX({qi('UpdatedAt')}) AS {qi('Latest')}, SUM({qi('Revision')}) AS {qi('Revisions')} FROM {t('FlowActions')}"))[0]
            # The sum of the revisions is part of the stamp: two writes within one timestamp tick (same count, same latest) still change it
            latest = _str(row["Latest"])
            return {"count": _num(row["N"]), "latest": None if latest is None else f"{latest}#{_num(row['Revisions'])}"}

        return await self._run(go)

    # -- flows ------------------------------------------------------------------------------------------------------------

    @staticmethod
    def _trigger(r: Record) -> Record:
        out: Record = {"type": str(r["TriggerType"])}
        for key, column in (("event", "TriggerEvent"), ("filter", "TriggerFilter"), ("cron", "TriggerCron"), ("timeZone", "TriggerTimeZone")):
            if _str(r.get(column)):
                out[key] = str(r[column])
        return out

    @staticmethod
    def _limits(r: Record) -> Record:
        return {"maxConcurrentRuns": _num(r.get("MaxConcurrentRuns")) or 10, "overlap": "skip" if str(r.get("Overlap")) == "skip" else "queue", "maxQueued": _num(r.get("MaxQueued")) or 1000}

    @staticmethod
    def _list_row(r: Record) -> Record:
        last = _str(r.get("LastRunId"))
        return {
            "id": str(r["Id"]), "name": str(r["Name"]), "title": str(r.get("Title") or ""), "description": str(r.get("Description") or ""),
            "enabled": _flag(r["Enabled"]), "publishedVersion": None if r.get("PublishedVersion") is None else _num(r["PublishedVersion"]),
            "hasDraftChanges": _flag(r["DraftChanged"]), "trigger": SqlFlowsStore._trigger(r), "limits": SqlFlowsStore._limits(r),
            "runners": _json(r.get("RunnersJson"), None),
            "scope": {"plugin": str(r["ScopePlugin"]), "id": str(r["ScopeId"])} if r.get("ScopePlugin") and r.get("ScopeId") else None,
            "origin": "code" if str(r["Origin"]) == "code" else "ui", "originSource": _str(r.get("OriginSource")), "originDetail": _str(r.get("OriginDetail")),
            **({"recipe": _json(r.get("RecipeJson"), None)} if _str(r.get("RecipeJson")) else {}),
            "contentHash": _str(r.get("ContentHash")), "missing": _flag(r["Missing"]), "enabledBySource": _flag(r["EnabledBySource"]),
            **({"lastTriggerError": _json(r.get("LastTriggerErrorJson"), None)} if _json(r.get("LastTriggerErrorJson"), None) else {}),
            "lastRun": {"id": last, "status": str(r.get("LastRunStatus")), "startedAt": _iso(r.get("LastRunAt")) or ""} if last else None,
            "createdAt": _iso(r["CreatedAt"]) or "", "createdBy": _str(r.get("CreatedBy")), "updatedAt": _iso(r["UpdatedAt"]) or "", "updatedBy": _str(r.get("UpdatedBy")),
        }

    @staticmethod
    def _flow(r: Record) -> Record:
        return {**SqlFlowsStore._list_row(r), "draft": _json(r.get("DraftJson"), {"schema": 1, "nodes": [], "edges": []}), "draftRevision": _num(r.get("DraftRevision"))}

    @staticmethod
    def _flow_fields(f: Record) -> list[tuple[str, Any]]:
        trigger, limits = f["trigger"], f["limits"]
        return [
            ("Name", f["name"]), ("Title", f["title"]), ("Description", f["description"]), ("Enabled", _bit(f["enabled"])), ("DraftJson", _dump(f["draft"])),
            ("PublishedVersion", f["publishedVersion"]), ("DraftChanged", _bit(f["hasDraftChanges"])), ("TriggerType", trigger["type"]), ("TriggerEvent", trigger.get("event")),
            ("TriggerFilter", trigger.get("filter")), ("MaxConcurrentRuns", limits["maxConcurrentRuns"]), ("Overlap", limits["overlap"]), ("MaxQueued", limits["maxQueued"]),
            ("RunnersJson", _dump_or_none(f.get("runners"))), ("ScopePlugin", (f.get("scope") or {}).get("plugin")), ("ScopeId", (f.get("scope") or {}).get("id")), ("TriggerCron", trigger.get("cron")), ("TriggerTimeZone", trigger.get("timeZone")), ("Origin", f["origin"]), ("OriginSource", f["originSource"]),
            ("OriginDetail", f["originDetail"]), ("RecipeJson", _dump(f["recipe"]) if f.get("recipe") else None), ("ContentHash", f["contentHash"]), ("Missing", _bit(f["missing"])), ("EnabledBySource", _bit(f["enabledBySource"])),
            ("UpdatedAt", f["updatedAt"]), ("UpdatedBy", f["updatedBy"]),
        ]

    async def list_flows(self, q=None, enabled=None, origin=None, paging=None, scope=None):
        async def go(db: QdSqlSession, t: Table, qi: Quote) -> Record:
            where: list[str] = []
            params: list[Any] = []
            if q and q.strip():
                like = _like(q.strip().lower())
                where.append(f"(LOWER({qi('Name')}) LIKE ? ESCAPE '!' OR LOWER({qi('Title')}) LIKE ? ESCAPE '!')")
                params += [like, like]
            if enabled is not None:
                where.append(f"{qi('Enabled')} = ?")
                params.append(_bit(enabled))
            if origin:
                where.append(f"{qi('Origin') if origin in ('ui', 'code') else qi('OriginSource')} = ?")
                params.append(origin)
            if scope:
                where.append(f"{qi('ScopePlugin')} = ? AND {qi('ScopeId')} = ?")
                params += [scope["plugin"], scope["id"]]
            clause = f" WHERE {' AND '.join(where)}" if where else ""
            total = _num((await db.query(f"SELECT COUNT(*) AS {qi('N')} FROM {t('Flows')}{clause}", params))[0]["N"])
            sql, page = _paging(db.dialect, paging)
            rows = await db.query(f"SELECT {self._cols(qi, _FLOW_LIST_COLUMNS)} FROM {t('Flows')}{clause} ORDER BY {qi('Name')}{sql}", [*params, *page])
            return {"items": [self._list_row(r) for r in rows], "total": total}

        return await self._run(go)

    async def list_trigger_flows(self):
        async def go(db: QdSqlSession, t: Table, qi: Quote) -> list[Record]:
            columns = ("Id", "Name", "PublishedVersion", "TriggerType", "TriggerEvent", "TriggerFilter", "TriggerCron", "TriggerTimeZone", "MaxConcurrentRuns", "Overlap", "MaxQueued")
            rows = await db.query(f"SELECT {self._cols(qi, columns)}, CASE WHEN {qi('LastTriggerErrorJson')} IS NULL THEN 0 ELSE 1 END AS {qi('HasError')} FROM {t('Flows')} WHERE {qi('Enabled')} = 1 AND {qi('PublishedVersion')} IS NOT NULL")
            return [{"id": str(r["Id"]), "name": str(r["Name"]), "publishedVersion": _num(r["PublishedVersion"]), "trigger": self._trigger(r), "limits": self._limits(r),
                     "hasTriggerError": _num(r.get("HasError")) == 1} for r in rows]

        return await self._run(go)

    async def get_flow(self, id_or_name):
        async def go(db: QdSqlSession, t: Table, qi: Quote) -> Optional[Record]:
            rows = await db.query(f"SELECT * FROM {t('Flows')} WHERE {qi('Id')} = ? OR {qi('Name')} = ?", [id_or_name, id_or_name])
            if not rows:
                return None
            return self._flow(next((r for r in rows if r["Id"] == id_or_name), rows[0]))

        return await self._run(go)

    async def _name_exists(self, name: str) -> bool:
        async def go(db: QdSqlSession, t: Table, qi: Quote) -> bool:
            return len(await db.query(f"SELECT {qi('Id')} FROM {t('Flows')} WHERE {qi('Name')} = ?", [name])) > 0

        return await self._run(go)

    async def insert_flow(self, flow):
        fields = self._flow_fields(flow)

        async def go(db: QdSqlSession, t: Table, qi: Quote) -> None:
            await db.query(
                f"INSERT INTO {t('Flows')} ({qi('Id')}, {self._cols(qi, [n for n, _ in fields])}, {qi('DraftRevision')}, {qi('CreatedAt')}, {qi('CreatedBy')}) VALUES (?, {_marks(len(fields))}, ?, ?, ?)",
                [flow["id"], *(v for _, v in fields), flow["draftRevision"], flow["createdAt"], flow["createdBy"]],
            )

        try:
            await self._run(go)
        except Exception as err:
            if is_unique_violation(err) and await self._name_exists(flow["name"]):
                raise FlowNameTakenError(flow["name"]) from err
            raise

    async def update_flow(self, flow, expected_revision):
        async def go(db: QdSqlSession, t: Table, qi: Quote) -> bool:
            hint, suffix = _lock(db.dialect)
            rows = await db.query(f"SELECT {qi('Id')} FROM {t('Flows')}{hint} WHERE {qi('Id')} = ? AND {qi('DraftRevision')} = ?{suffix}", [flow["id"], expected_revision])
            if not rows:
                return False
            fields = self._flow_fields(flow)
            await db.query(f"UPDATE {t('Flows')} SET {', '.join(f'{qi(n)} = ?' for n, _ in fields)}, {qi('DraftRevision')} = ? WHERE {qi('Id')} = ?",
                           [*(v for _, v in fields), expected_revision + 1, flow["id"]])
            return True

        try:
            return await self._tx(go)
        except Exception as err:
            if is_unique_violation(err):
                raise FlowNameTakenError(flow["name"]) from err
            raise

    async def record_trigger_error(self, flow_id, error, min_interval_ms):
        async def go(db: QdSqlSession, t: Table, qi: Quote) -> bool:
            hint, suffix = _lock(db.dialect)
            rows = await db.query(f"SELECT {qi('LastTriggerErrorJson')} FROM {t('Flows')}{hint} WHERE {qi('Id')} = ?{suffix}", [flow_id])
            if not rows:
                return False
            stored = _json(rows[0].get("LastTriggerErrorJson"), None)
            if stored and _epoch_ms(error["at"]) - _epoch_ms(stored["at"]) < min_interval_ms:
                return False
            await db.query(f"UPDATE {t('Flows')} SET {qi('LastTriggerErrorJson')} = ? WHERE {qi('Id')} = ?", [_dump(error), flow_id])
            return True

        return await self._tx(go)

    async def clear_trigger_error(self, flow_ids):
        if not flow_ids:
            return 0

        async def go(db: QdSqlSession, t: Table, qi: Quote) -> int:
            where = f"{qi('Id')} IN ({', '.join('?' for _ in flow_ids)}) AND {qi('LastTriggerErrorJson')} IS NOT NULL"
            have = _num((await db.query(f"SELECT COUNT(*) AS {qi('N')} FROM {t('Flows')} WHERE {where}", list(flow_ids)))[0].get("N"))
            if have > 0:
                await db.query(f"UPDATE {t('Flows')} SET {qi('LastTriggerErrorJson')} = NULL WHERE {where}", list(flow_ids))
            return have

        return await self._tx(go)

    async def set_flow_state(self, flow_id, patch, updated_at, updated_by=...):
        sets: list[tuple[str, Any]] = []
        for key, column in (("enabled", "Enabled"), ("missing", "Missing"), ("enabledBySource", "EnabledBySource"), ("draftChanged", "DraftChanged")):
            if key in patch:
                sets.append((column, _bit(patch[key])))
        for key, column in (("publishedVersion", "PublishedVersion"), ("contentHash", "ContentHash"), ("origin", "Origin"), ("originSource", "OriginSource"), ("originDetail", "OriginDetail")):
            if key in patch:
                sets.append((column, patch[key]))
        if "trigger" in patch:
            trigger = patch["trigger"]
            sets += [("TriggerType", trigger["type"]), ("TriggerEvent", trigger.get("event")), ("TriggerFilter", trigger.get("filter")), ("TriggerCron", trigger.get("cron")), ("TriggerTimeZone", trigger.get("timeZone"))]
        if "limits" in patch:
            limits = patch["limits"]
            sets += [("MaxConcurrentRuns", limits["maxConcurrentRuns"]), ("Overlap", limits["overlap"]), ("MaxQueued", limits["maxQueued"])]
        if "runners" in patch:
            sets.append(("RunnersJson", _dump_or_none(patch["runners"] or None)))
        if "recipe" in patch:
            sets.append(("RecipeJson", _dump(patch["recipe"]) if patch["recipe"] else None))
        if "scope" in patch:
            sets += [("ScopePlugin", (patch["scope"] or {}).get("plugin")), ("ScopeId", (patch["scope"] or {}).get("id"))]
        sets.append(("UpdatedAt", updated_at))
        if updated_by is not ...:
            sets.append(("UpdatedBy", updated_by))

        async def go(db: QdSqlSession, t: Table, qi: Quote) -> bool:
            hint, suffix = _lock(db.dialect)
            if not await db.query(f"SELECT {qi('Id')} FROM {t('Flows')}{hint} WHERE {qi('Id')} = ?{suffix}", [flow_id]):
                return False
            await db.query(f"UPDATE {t('Flows')} SET {', '.join(f'{qi(n)} = ?' for n, _ in sets)} WHERE {qi('Id')} = ?", [*(v for _, v in sets), flow_id])
            return True

        return await self._tx(go)

    @staticmethod
    async def _delete_tasks_of(db: QdSqlSession, t: Table, qi: Quote, run_ids: str, params: list[Any]) -> None:
        """Deletes the tasks (and their actors) of the runs a sub-select or a list of marks names."""
        await db.query(f"DELETE FROM {t('FlowTaskActors')} WHERE {qi('TaskId')} IN (SELECT {qi('Id')} FROM {t('FlowTasks')} WHERE {qi('RunId')} IN ({run_ids}))", params)
        await db.query(f"DELETE FROM {t('FlowTasks')} WHERE {qi('RunId')} IN ({run_ids})", params)

    async def delete_flow(self, flow_id):
        async def go(db: QdSqlSession, t: Table, qi: Quote) -> None:
            await db.query(f"DELETE FROM {t('FlowRunSteps')} WHERE {qi('RunId')} IN (SELECT {qi('Id')} FROM {t('FlowRuns')} WHERE {qi('FlowId')} = ?)", [flow_id])
            await self._delete_tasks_of(db, t, qi, f"SELECT {qi('Id')} FROM {t('FlowRuns')} WHERE {qi('FlowId')} = ?", [flow_id])
            await db.query(f"DELETE FROM {t('FlowEventWaits')} WHERE {qi('RunId')} IN (SELECT {qi('Id')} FROM {t('FlowRuns')} WHERE {qi('FlowId')} = ?)", [flow_id])
            await db.query(f"DELETE FROM {t('FlowRuns')} WHERE {qi('FlowId')} = ?", [flow_id])
            await db.query(f"DELETE FROM {t('FlowVersions')} WHERE {qi('FlowId')} = ?", [flow_id])
            await db.query(f"DELETE FROM {t('FlowHooks')} WHERE {qi('FlowId')} = ?", [flow_id])
            await db.query(f"DELETE FROM {t('Flows')} WHERE {qi('Id')} = ?", [flow_id])

        await self._tx(go)

    async def change_stamp(self):
        async def go(db: QdSqlSession, t: Table, qi: Quote) -> Record:
            row = (await db.query(f"SELECT COUNT(*) AS {qi('N')}, MAX({qi('UpdatedAt')}) AS {qi('Latest')} FROM {t('Flows')}"))[0]
            return {"count": _num(row["N"]), "latest": _str(row["Latest"])}

        return await self._run(go)

    # -- versions ---------------------------------------------------------------------------------------------------------

    @staticmethod
    def _version_list(r: Record) -> Record:
        return {"flowId": str(r["FlowId"]), "version": _num(r["Version"]), "note": _str(r.get("Note")), "publishedAt": _iso(r["PublishedAt"]) or "", "publishedBy": _str(r.get("PublishedBy"))}

    async def insert_version(self, version):
        async def go(db: QdSqlSession, t: Table, qi: Quote) -> None:
            await db.query(f"INSERT INTO {t('FlowVersions')} ({self._cols(qi, ['FlowId', 'Version', 'DefinitionJson', 'Note', 'PublishedAt', 'PublishedBy'])}) VALUES (?, ?, ?, ?, ?, ?)",
                           [version["flowId"], version["version"], _dump(version["definition"]), version.get("note"), version["publishedAt"], version.get("publishedBy")])

        await self._run(go)

    async def get_version(self, flow_id, version):
        async def go(db: QdSqlSession, t: Table, qi: Quote) -> Optional[Record]:
            rows = await db.query(f"SELECT * FROM {t('FlowVersions')} WHERE {qi('FlowId')} = ? AND {qi('Version')} = ?", [flow_id, version])
            if not rows:
                return None
            return {**self._version_list(rows[0]), "definition": _json(rows[0]["DefinitionJson"], {"schema": 1, "nodes": [], "edges": []})}

        return await self._run(go)

    async def list_versions(self, flow_id, paging=None):
        async def go(db: QdSqlSession, t: Table, qi: Quote) -> Record:
            total = _num((await db.query(f"SELECT COUNT(*) AS {qi('N')} FROM {t('FlowVersions')} WHERE {qi('FlowId')} = ?", [flow_id]))[0]["N"])
            sql, page = _paging(db.dialect, paging)
            rows = await db.query(f"SELECT {self._cols(qi, _VERSION_LIST_COLUMNS)} FROM {t('FlowVersions')} WHERE {qi('FlowId')} = ? ORDER BY {qi('Version')} DESC{sql}", [flow_id, *page])
            return {"items": [self._version_list(r) for r in rows], "total": total}

        return await self._run(go)

    # -- runs -------------------------------------------------------------------------------------------------------------

    @staticmethod
    def _run_fields(r: Record) -> list[tuple[str, Any]]:
        return [
            ("FlowId", r["flowId"]), ("FlowName", r["flowName"]), ("FlowVersion", r["flowVersion"]), ("Status", r["status"]), ("TriggerJson", _dump(r.get("trigger"))),
            ("InputJson", _dump(r.get("input"))), ("StateJson", _dump(r["state"])), ("OutputJson", _dump_or_none(r.get("output"))), ("ErrorJson", _dump_or_none(r.get("error"))),
            ("DraftDefinitionJson", _dump_or_none(r.get("draftDefinition"))), ("CorrelationId", r["correlationId"]), ("Hops", r["hops"]), ("DedupKey", r.get("dedupKey")),
            ("CancelRequested", _bit(r["cancelRequested"])), ("StartedBy", _dump_or_none(r.get("startedBy"))), ("CreatedAt", r["createdAt"]), ("StartedAt", r.get("startedAt")),
            ("CompletedAt", r.get("completedAt")), ("WakeAt", r.get("wakeAt")), ("ClaimToken", r.get("claimToken")), ("LeaseUntil", r.get("leaseUntil")),
            ("Debug", _bit(r.get("debug") is True)), ("WaitKind", r.get("waitKind")), ("WaitNodeId", r.get("waitNodeId")), ("WaitSince", r.get("waitSince")),
            ("WaitRef", r.get("waitRef")), ("WaitDetail", r.get("waitDetail")), ("WaitDataJson", _dump_or_none(r.get("waitData"))),
        ]

    @staticmethod
    def _run_list(r: Record) -> Record:
        return {
            "id": str(r["Id"]), "flowId": str(r["FlowId"]), "flowName": str(r["FlowName"]), "flowVersion": _num(r["FlowVersion"]), "status": str(r["Status"]),
            "error": _json(r.get("ErrorJson"), None), "correlationId": str(r["CorrelationId"]), "hops": _num(r["Hops"]), "cancelRequested": _flag(r["CancelRequested"]),
            "startedBy": _json(r.get("StartedBy"), None), "createdAt": _iso(r["CreatedAt"]) or "", "startedAt": _iso(r.get("StartedAt")), "completedAt": _iso(r.get("CompletedAt")),
            "debug": _flag(r.get("Debug")), "waitKind": _str(r.get("WaitKind")), "waitNodeId": _str(r.get("WaitNodeId")), "waitSince": _iso(r.get("WaitSince")),
            "wakeAt": _iso(r.get("WakeAt")), "waitRef": _str(r.get("WaitRef")), "waitDetail": _str(r.get("WaitDetail")), "waitData": _json(r.get("WaitDataJson"), None),
        }

    @staticmethod
    def _run_record(r: Record) -> Record:
        return {
            **SqlFlowsStore._run_list(r), "trigger": _json(r.get("TriggerJson"), None), "input": _json(r.get("InputJson"), None),
            "state": _json(r.get("StateJson"), {"tokens": [], "vars": {}, "steps": {}, "visits": {}, "stepCount": 0}), "output": _json(r.get("OutputJson"), None),
            "draftDefinition": _json(r.get("DraftDefinitionJson"), None), "dedupKey": _str(r.get("DedupKey")),
            "claimToken": _str(r.get("ClaimToken")), "leaseUntil": _iso(r.get("LeaseUntil")),
        }

    @staticmethod
    async def _touch_last_run(db: QdSqlSession, t: Table, q: Quote, run: Record) -> None:
        """The flow's last-run columns follow the newest run (moved inside the write's own transaction)."""
        at = run.get("startedAt") or run["createdAt"]
        await db.query(
            f"UPDATE {t('Flows')} SET {q('LastRunId')} = ?, {q('LastRunStatus')} = ?, {q('LastRunAt')} = ? WHERE {q('Id')} = ? AND "
            f"({q('LastRunId')} IS NULL OR {q('LastRunId')} = ? OR {q('LastRunAt')} IS NULL OR {q('LastRunAt')} <= ?)",
            [run["id"], run["status"], at, run["flowId"], run["id"], at],
        )

    async def _insert_run_row(self, db: QdSqlSession, t: Table, q: Quote, run: Record) -> None:
        fields = self._run_fields(run)
        await db.query(f"INSERT INTO {t('FlowRuns')} ({q('Id')}, {self._cols(q, [n for n, _ in fields])}) VALUES (?, {_marks(len(fields))})", [run["id"], *(v for _, v in fields)])
        await self._touch_last_run(db, t, q, run)

    @staticmethod
    async def _dedup_exists(db: QdSqlSession, t: Table, q: Quote, keys: list[str]) -> set[str]:
        found: set[str] = set()
        for i in range(0, len(keys), _CHUNK):
            chunk = keys[i:i + _CHUNK]
            rows = await db.query(f"SELECT {q('DedupKey')} FROM {t('FlowRuns')} WHERE {q('DedupKey')} IN ({_marks(len(chunk))})", chunk)
            found.update(str(r["DedupKey"]) for r in rows)
        return found

    async def run_id_of_dedup_key(self, key):
        async def go(db: QdSqlSession, t: Table, q: Quote) -> Optional[str]:
            rows = await db.query(f"SELECT {q('Id')} FROM {t('FlowRuns')} WHERE {q('DedupKey')} = ?", [key])
            return str(rows[0]["Id"]) if rows else None

        return await self._run(go)

    async def insert_run(self, run):
        async def go(db: QdSqlSession, t: Table, q: Quote) -> bool:
            if run.get("dedupKey") and await self._dedup_exists(db, t, q, [run["dedupKey"]]):
                return False
            await self._insert_run_row(db, t, q, run)
            return True

        try:
            return await self._tx(go)
        except Exception as err:
            # Another instance inserted the same key between the check and the insert
            if run.get("dedupKey") and is_unique_violation(err):
                return False
            raise

    async def insert_runs(self, runs):
        if not runs:
            return 0

        async def go(db: QdSqlSession, t: Table, q: Quote) -> int:
            existing = await self._dedup_exists(db, t, q, [r["dedupKey"] for r in runs if r.get("dedupKey")])
            fresh: list[Record] = []
            for run in runs:
                key = run.get("dedupKey")
                if key:
                    if key in existing:
                        continue
                    existing.add(key)
                fresh.append(run)
            # Multi-row inserts of at most 50 rows (22 parameters a row, under every dialect's limit), then one last-run update per flow
            for i in range(0, len(fresh), 50):
                chunk = fresh[i:i + 50]
                names = [n for n, _ in self._run_fields(chunk[0])]
                row = f"(?, {_marks(len(names))})"
                params: list[Any] = []
                for run in chunk:
                    params += [run["id"], *(v for _, v in self._run_fields(run))]
                await db.query(f"INSERT INTO {t('FlowRuns')} ({q('Id')}, {self._cols(q, names)}) VALUES {', '.join(row for _ in chunk)}", params)
            latest: dict[str, Record] = {}
            for run in fresh:
                seen = latest.get(run["flowId"])
                if seen is None or (run.get("startedAt") or run["createdAt"]) >= (seen.get("startedAt") or seen["createdAt"]):
                    latest[run["flowId"]] = run
            for run in latest.values():
                await self._touch_last_run(db, t, q, run)
            return len(fresh)

        try:
            return await self._tx(go)
        except Exception as err:
            if not is_unique_violation(err):
                raise
            # A race with another instance on a key: one by one, each its own transaction
            added = 0
            for run in runs:
                if await self.insert_run(run):
                    added += 1
            return added

    async def active_run_counts(self, flow_ids=None):
        if flow_ids is not None and not flow_ids:
            return {}

        async def go(db: QdSqlSession, t: Table, q: Quote) -> dict[str, int]:
            only = f" AND {q('FlowId')} IN ({_marks(len(flow_ids))})" if flow_ids is not None else ""
            rows = await db.query(
                f"SELECT {q('FlowId')}, COUNT(*) AS {q('N')} FROM {t('FlowRuns')} WHERE {q('Status')} IN ({_marks(len(SLOT_RUN_STATUSES))}){only} GROUP BY {q('FlowId')}",
                [*SLOT_RUN_STATUSES, *(flow_ids or [])],
            )
            return {str(r["FlowId"]): _num(r["N"]) for r in rows}

        return await self._run(go)

    async def run_counts(self, flow_ids):
        if not flow_ids:
            return {}

        async def go(db: QdSqlSession, t: Table, q: Quote) -> dict[str, dict[str, int]]:
            rows = await db.query(
                f"SELECT {q('FlowId')}, {q('Status')}, COUNT(*) AS {q('N')} FROM {t('FlowRuns')} WHERE {q('Status')} IN ({_marks(len(ACTIVE_RUN_STATUSES))}) "
                f"AND {q('FlowId')} IN ({_marks(len(flow_ids))}) GROUP BY {q('FlowId')}, {q('Status')}",
                [*ACTIVE_RUN_STATUSES, *flow_ids],
            )
            counts: dict[str, dict[str, int]] = {}
            for r in rows:
                c = counts.setdefault(str(r["FlowId"]), {"queued": 0, "active": 0})
                c["queued" if str(r["Status"]) == "queued" else "active"] += _num(r["N"])
            return counts

        return await self._run(go)

    async def queued_run_count(self, flow_id):
        async def go(db: QdSqlSession, t: Table, q: Quote) -> int:
            return _num((await db.query(f"SELECT COUNT(*) AS {q('N')} FROM {t('FlowRuns')} WHERE {q('FlowId')} = ? AND {q('Status')} = 'queued'", [flow_id]))[0]["N"])

        return await self._run(go)

    async def unfinished_run_count(self, flow_id):
        async def go(db: QdSqlSession, t: Table, q: Quote) -> int:
            rows = await db.query(f"SELECT COUNT(*) AS {q('N')} FROM {t('FlowRuns')} WHERE {q('FlowId')} = ? AND {q('Status')} IN ({_marks(len(ACTIVE_RUN_STATUSES))})", [flow_id, *ACTIVE_RUN_STATUSES])
            return _num(rows[0]["N"])

        return await self._run(go)

    @staticmethod
    def _due_condition(q: Quote) -> str:
        """``queued``, ``waiting`` and due, or ``running`` with an expired or released lease (parameters: now, now)."""
        return (f"({q('Status')} = 'queued' OR ({q('Status')} = 'waiting' AND {q('WakeAt')} <= ?) OR "
                f"({q('Status')} = 'running' AND ({q('LeaseUntil')} IS NULL OR {q('LeaseUntil')} < ?)))")

    @staticmethod
    async def _pick_runs(db: QdSqlSession, t: Table, q: Quote, candidates: list[dict[str, Any]], limit: int, max_concurrent: Callable[[str], int]) -> list[str]:
        """Which of the candidates to claim: those with a cancel requested or no slot to take, and queued ones while their flow has a free slot."""
        if not candidates:
            return []
        queued_flows = list(dict.fromkeys(str(r["FlowId"]) for r in candidates if r["Status"] == "queued" and not _flag(r["CancelRequested"])))
        active: dict[str, int] = {}
        if queued_flows:
            # Grouped by flow over the (Status, FlowId) index alone: a ``FlowId IN (...)`` filter made planners walk each flow's whole history
            rows = await db.query(
                f"SELECT {q('FlowId')}, COUNT(*) AS {q('N')} FROM {t('FlowRuns')} WHERE {q('Status')} IN ({_marks(len(SLOT_RUN_STATUSES))}) GROUP BY {q('FlowId')}",
                list(SLOT_RUN_STATUSES),
            )
            active = {str(r["FlowId"]): _num(r["N"]) for r in rows}
        taken: dict[str, int] = {}
        ids: list[str] = []
        for r in candidates:
            if len(ids) >= limit:
                break
            # A run with a cancel requested needs no slot: the engine only ends it
            if r["Status"] == "queued" and not _flag(r["CancelRequested"]):
                flow_id = str(r["FlowId"])
                if active.get(flow_id, 0) + taken.get(flow_id, 0) >= max_concurrent(flow_id):
                    continue
                taken[flow_id] = taken.get(flow_id, 0) + 1
            ids.append(str(r["Id"]))
        return ids

    async def claim_runs(self, now, limit, token, lease_until, max_concurrent):
        async def find(db: QdSqlSession, t: Table, q: Quote) -> tuple[list[dict[str, Any]], list[str], bool]:
            cap = max(limit * CLAIM_CANDIDATE_FACTOR, 100)
            sql, page = _paging(db.dialect, PageRequest(1, cap, 0))

            # The one query of an idle tick: ids and flows of what is due, oldest first (no document column).  One branch per kind of
            # due run, each on its own index and cut at ``cap``, so the cost follows the work taken and not the backlog
            def branch(where: str, order: str) -> str:
                return (f"SELECT * FROM (SELECT {q('Id')}, {q('FlowId')}, {q('Status')}, {q('CancelRequested')}, {q('CreatedAt')} FROM {t('FlowRuns')} "
                        f"WHERE {where} ORDER BY {order}{sql}) AS {q('due')}")

            candidates = await db.query(
                " UNION ALL ".join([
                    branch(f"{q('Status')} = 'queued'", f"{q('CreatedAt')}, {q('Id')}"),
                    branch(f"{q('Status')} = 'waiting' AND {q('WakeAt')} <= ?", f"{q('WakeAt')}, {q('Id')}"),
                    branch(f"{q('Status')} = 'running' AND ({q('LeaseUntil')} IS NULL OR {q('LeaseUntil')} < ?)", f"{q('CreatedAt')}, {q('Id')}"),
                ]) + f" ORDER BY {q('CreatedAt')}, {q('Id')}{sql}",
                # queued; waiting and due; running and unclaimed or expired (each cut at ``cap``), then the cut of the union
                [*page, now, *page, now, *page, *page],
            )
            needs_slot = [r for r in candidates if r["Status"] == "queued" and not _flag(r["CancelRequested"])]
            # Slots are counted in the same transaction as the claim under a lock on the flows concerned, but only where another instance can interfere
            # (SQLite has one writer)
            if not needs_slot or db.dialect == "sqlite":
                return candidates, await self._pick_runs(db, t, q, candidates, limit, max_concurrent), False
            return candidates, [], True

        candidates, picked, locked = await self._run(find)
        if not candidates:
            return []

        async def take(db: QdSqlSession, t: Table, q: Quote, ids: list[str]) -> list[Record]:
            if not ids:
                return []
            # One conditional update for all of them: a run another instance took meanwhile no longer matches
            await db.query(
                f"UPDATE {t('FlowRuns')} SET {q('Status')} = 'running', {q('ClaimToken')} = ?, {q('LeaseUntil')} = ?, {q('WaitKind')} = NULL, {q('WaitNodeId')} = NULL, {q('WaitSince')} = NULL, "
                f"{q('WaitRef')} = NULL, {q('WaitDetail')} = NULL, {q('WaitDataJson')} = NULL WHERE {q('Id')} IN ({_marks(len(ids))}) AND {self._due_condition(q)}",
                [token, lease_until, *ids, now, now],
            )
            rows = await db.query(f"SELECT * FROM {t('FlowRuns')} WHERE {q('ClaimToken')} = ? AND {q('Id')} IN ({_marks(len(ids))}) ORDER BY {q('CreatedAt')}, {q('Id')}", [token, *ids])
            return [self._run_record(r) for r in rows]

        if not locked:
            return [] if not picked else await self._tx(lambda db, t, q: take(db, t, q, picked))

        async def counted(db: QdSqlSession, t: Table, q: Quote) -> list[Record]:
            # The flows that have queued candidates are locked in key order (no deadlock between instances), then their slots are counted: an instance
            # that comes second waits here and sees what the first one claimed
            flows = sorted({str(r["FlowId"]) for r in candidates if r["Status"] == "queued" and not _flag(r["CancelRequested"])})
            hint, suffix = _lock(db.dialect)
            await db.query(f"SELECT {q('Id')} FROM {t('Flows')}{hint} WHERE {q('Id')} IN ({_marks(len(flows))}) ORDER BY {q('Id')}{suffix}", flows)
            # The candidates were read before the lock: what another instance took meanwhile is not offered again (it would use up a slot of this pick)
            still = {str(r["Id"]) for r in await db.query(
                f"SELECT {q('Id')} FROM {t('FlowRuns')} WHERE {q('Id')} IN ({_marks(len(candidates))}) AND {self._due_condition(q)}", [*(str(r["Id"]) for r in candidates), now, now])}
            fresh = [r for r in candidates if str(r["Id"]) in still]
            return await take(db, t, q, await self._pick_runs(db, t, q, fresh, limit, max_concurrent))

        return await self._tx(counted)

    @staticmethod
    def _step_fields(s: Record) -> list[tuple[str, Any]]:
        return [
            ("NodeId", s["nodeId"]), ("Type", s["type"]), ("Status", s["status"]), ("Visit", s["visit"]), ("Attempt", s["attempt"]), ("Port", s.get("port")),
            ("InputJson", _dump_or_none(s.get("input"))), ("OutputJson", _dump_or_none(s.get("output"))), ("ErrorJson", _dump_or_none(s.get("error"))),
            ("StartedAt", s["startedAt"]), ("CompletedAt", s.get("completedAt")), ("TraceJson", _dump_or_none(s.get("trace"))),
        ]

    async def _insert_steps(self, db: QdSqlSession, t: Table, q: Quote, steps: list[Record]) -> None:
        """Step rows in multi-row inserts of at most 100 rows (13 parameters a row, under every dialect's limit), not one statement each."""
        for i in range(0, len(steps), 100):
            chunk = steps[i:i + 100]
            names = [n for n, _ in self._step_fields(chunk[0])]
            row = f"(?, ?, {_marks(len(names))})"
            params: list[Any] = []
            for step in chunk:
                params += [step["runId"], step["seq"], *(v for _, v in self._step_fields(step))]
            await db.query(f"INSERT INTO {t('FlowRunSteps')} ({q('RunId')}, {q('Seq')}, {self._cols(q, names)}) VALUES {', '.join(row for _ in chunk)}", params)

    async def _update_step(self, db: QdSqlSession, t: Table, q: Quote, step: Record) -> None:
        fields = self._step_fields(step)
        await db.query(f"UPDATE {t('FlowRunSteps')} SET {', '.join(f'{q(n)} = ?' for n, _ in fields)} WHERE {q('RunId')} = ? AND {q('Seq')} = ?", [*(v for _, v in fields), step["runId"], step["seq"]])

    async def save_run(self, run, claim_token, insert_steps=None, update_steps=None):
        async def go(db: QdSqlSession, t: Table, q: Quote) -> bool:
            hint, suffix = _lock(db.dialect)
            held = await db.query(f"SELECT {q('Id')}, {q('PendingJson')}, {q('CancelRequested')}, {q('StartedAt')} FROM {t('FlowRuns')}{hint} WHERE {q('Id')} = ? AND {q('ClaimToken')} = ?{suffix}", [run["id"], claim_token])
            if not held:
                return False
            # A cancel asked for while the step ran: a run that parks is due at once (the epoch), whatever it waits for
            cancel_asked = bool(held[0]["CancelRequested"])
            # A signal that came while the step executed is handed to it as it parks, in this same write (one order of the two always sees the other);
            # kept signals go with a finished run
            kept = _json(held[0]["PendingJson"], [])
            row = {**run, "wakeAt": "1970-01-01T00:00:00.000Z"} if run["status"] == "waiting" and cancel_asked else run
            pending: Any = "unchanged"
            if kept and run["status"] in FINISHED_RUN_STATUSES:
                pending = None
            elif kept and run["status"] == "waiting":
                tok = run["state"]["tokens"][0] if run["state"]["tokens"] else None
                at = next((i for i, k in enumerate(kept) if k["nodeId"] == tok["nodeId"] and k["visit"] == tok["visit"]), -1) if tok and tok.get("signal") and not tok.get("result") else -1
                if at >= 0:
                    tok["result"] = kept.pop(at)["result"]
                    row = {**run, "wakeAt": "1970-01-01T00:00:00.000Z"}
                    pending = _dump(kept) if kept else None
            # CancelRequested is written only by request_cancel: a cancel made while the run works is not overwritten
            fields = [(n, v) for n, v in self._run_fields(row) if n != "CancelRequested"]
            if pending != "unchanged":
                fields.append(("PendingJson", pending))
            await db.query(f"UPDATE {t('FlowRuns')} SET {', '.join(f'{q(n)} = ?' for n, _ in fields)} WHERE {q('Id')} = ?", [*(v for _, v in fields), run["id"]])
            inserts = insert_steps or []
            if inserts:
                await db.query(f"DELETE FROM {t('FlowRunSteps')} WHERE {q('RunId')} = ? AND {q('Seq')} IN ({_marks(len(inserts))})", [run["id"], *(s["seq"] for s in inserts)])
                await self._insert_steps(db, t, q, inserts)
            for step in update_steps or []:
                await self._update_step(db, t, q, step)
            # The flow's row is written when a run starts and when it ends, not at every checkpoint (it is one row all the runs of a flow would queue on)
            if (held[0].get("StartedAt") is None and run.get("startedAt")) or run["status"] in FINISHED_RUN_STATUSES:
                await self._touch_last_run(db, t, q, run)
            return True

        return await self._tx(go)

    async def renew_lease(self, run_id, claim_token, lease_until):
        async def go(db: QdSqlSession, t: Table, q: Quote) -> bool:
            hint, suffix = _lock(db.dialect)
            if not await db.query(f"SELECT {q('Id')} FROM {t('FlowRuns')}{hint} WHERE {q('Id')} = ? AND {q('ClaimToken')} = ? AND {q('Status')} = 'running'{suffix}", [run_id, claim_token]):
                return False
            await db.query(f"UPDATE {t('FlowRuns')} SET {q('LeaseUntil')} = ? WHERE {q('Id')} = ? AND {q('ClaimToken')} = ?", [lease_until, run_id, claim_token])
            return True

        return await self._tx(go)

    async def release_claim(self, run_id, claim_token):
        async def go(db: QdSqlSession, t: Table, q: Quote) -> bool:
            hint, suffix = _lock(db.dialect)
            if not await db.query(f"SELECT {q('Id')} FROM {t('FlowRuns')}{hint} WHERE {q('Id')} = ? AND {q('ClaimToken')} = ?{suffix}", [run_id, claim_token]):
                return False
            await db.query(f"UPDATE {t('FlowRuns')} SET {q('ClaimToken')} = NULL, {q('LeaseUntil')} = NULL WHERE {q('Id')} = ? AND {q('ClaimToken')} = ?", [run_id, claim_token])
            return True

        return await self._tx(go)

    async def get_run(self, run_id):
        async def go(db: QdSqlSession, t: Table, q: Quote) -> Optional[Record]:
            rows = await db.query(f"SELECT * FROM {t('FlowRuns')} WHERE {q('Id')} = ?", [run_id])
            return self._run_record(rows[0]) if rows else None

        return await self._run(go)

    async def list_runs(self, flow_id=None, status=None, from_=None, to=None, paging=None, waiting_for=None, worker_before=None, waiting_before=None, debug=None, sort=None):
        async def go(db: QdSqlSession, t: Table, q: Quote) -> Record:
            where: list[str] = []
            params: list[Any] = []
            if flow_id:
                where.append(f"{q('FlowId')} = ?")
                params.append(flow_id)
            if from_:
                where.append(f"{q('CreatedAt')} >= ?")
                params.append(from_)
            if to:
                where.append(f"{q('CreatedAt')} < ?")
                params.append(to)
            if waiting_for:
                # Stored kinds, and the two read from the queued runs: the flows whose active runs fill their limit are found by one grouped count
                stored = [k for k in waiting_for if k not in ("queue", "worker")]
                full = (f"{q('FlowId')} IN (SELECT f.{q('Id')} FROM {t('Flows')} f WHERE f.{q('MaxConcurrentRuns')} <= "
                        f"(SELECT COUNT(*) FROM {t('FlowRuns')} a WHERE a.{q('FlowId')} = f.{q('Id')} AND a.{q('Status')} IN ({_marks(len(SLOT_RUN_STATUSES))})))")
                parts: list[str] = []
                ps: list[Any] = []
                if stored:
                    parts.append(f"{q('WaitKind')} IN ({_marks(len(stored))})")
                    ps.extend(stored)
                if "queue" in waiting_for:
                    parts.append(f"({q('Status')} = 'queued' AND {full})")
                    ps.extend(SLOT_RUN_STATUSES)
                if "worker" in waiting_for:
                    parts.append(f"({q('Status')} = 'queued' AND NOT {full}{(' AND ' + q('CreatedAt') + ' < ?') if worker_before else ''})")
                    ps.extend([*SLOT_RUN_STATUSES, *([worker_before] if worker_before else [])])
                where.append(f"({' OR '.join(parts)})")
                params.extend(ps)
            if waiting_before:
                where.append(f"{q('WaitSince')} <= ?")
                params.append(waiting_before)
            if debug is not None:
                where.append(f"{q('Debug')} = 1" if debug else f"({q('Debug')} IS NULL OR {q('Debug')} = 0)")
            statuses = [] if status is None else list(status) if isinstance(status, (list, tuple)) else [status]
            paging_ = paging or PageRequest()
            sql, page = _paging(db.dialect, paging_)
            order = f"{q('WaitSince')} ASC, {q('Id')} ASC" if sort == "waiting" else f"{q('CreatedAt')} DESC, {q('Id')} DESC"
            cols = self._cols(q, _RUN_LIST_COLUMNS)
            if len(statuses) >= 2:
                # One query per status, each on the (Status, CreatedAt) index and cut at what the page can need, then the cut of the
                # union: the cost follows the page and not the history (one ``Status IN (...)`` condition made planners sort every run)
                def clause(extra: str) -> str:
                    return " WHERE " + " AND ".join([extra, *where])

                cut_sql, cut = _paging(db.dialect, PageRequest(1, paging_.skip + paging_.size, 0))
                rows = await db.query(
                    " UNION ALL ".join(
                        f"SELECT {cols} FROM (SELECT {cols} FROM {t('FlowRuns')}{clause(q('Status') + ' = ?')} ORDER BY {order}{cut_sql}) AS {q(f's{i}')}" for i in range(len(statuses))
                    ) + f" ORDER BY {order}{sql}",
                    [*(v for st in statuses for v in (st, *params, *cut)), *page],
                )
                counted = await db.query(
                    f"SELECT SUM({q('N')}) AS {q('N')} FROM (" + " UNION ALL ".join(f"SELECT COUNT(*) AS {q('N')} FROM {t('FlowRuns')}{clause(q('Status') + ' = ?')}" for _ in statuses) + f") AS {q('counts')}",
                    [v for st in statuses for v in (st, *params)],
                )
                return {"items": [self._run_list(r) for r in rows], "total": _num(counted[0]["N"])}
            if len(statuses) == 1:
                where.append(f"{q('Status')} = ?")
                params.append(statuses[0])
            clause_all = f" WHERE {' AND '.join(where)}" if where else ""
            total = _num((await db.query(f"SELECT COUNT(*) AS {q('N')} FROM {t('FlowRuns')}{clause_all}", params))[0]["N"])
            rows = await db.query(f"SELECT {cols} FROM {t('FlowRuns')}{clause_all} ORDER BY {order}{sql}", [*params, *page])
            return {"items": [self._run_list(r) for r in rows], "total": total}

        return await self._run(go)

    async def run_stats(self, from_, to, bucket_seconds, sample_limit):
        async def go(db: QdSqlSession, t: Table, q: Quote) -> Record:
            runs = t("FlowRuns")
            span = f"{q('CreatedAt')} >= ? AND {q('CreatedAt')} < ?"
            args = [from_, to]
            # Times are stored as ISO strings, so a bucket is a prefix of the string (minute: 16 characters, hour: 13); epoch arithmetic is not portable.
            # The length is a literal: a parameter would make the SELECT and GROUP BY expressions differ on PostgreSQL
            length = 16 if bucket_seconds == 60 else 13
            bucket = f"{'SUBSTRING' if db.dialect == 'mssql' else 'SUBSTR'}({q('CreatedAt')}, 1, {length})"
            done = f"COALESCE({q('CompletedAt')}, {q('CreatedAt')})"
            flow_rows = await db.query(f"SELECT COUNT(*) AS {q('Total')}, SUM(CASE WHEN {q('Enabled')} = 1 THEN 1 ELSE 0 END) AS {q('EnabledN')} FROM {t('Flows')}")
            now_rows = await db.query(f"SELECT {q('Status')}, COUNT(*) AS {q('N')}, MIN({q('WaitSince')}) AS {q('Since')} FROM {runs} WHERE {q('Status')} IN ({_marks(len(ACTIVE_RUN_STATUSES))}) GROUP BY {q('Status')}",
                                      list(ACTIVE_RUN_STATUSES))
            flow_groups = await db.query(f"SELECT {q('FlowId')}, {q('FlowName')}, {q('Status')}, COUNT(*) AS {q('N')}, MAX({q('CreatedAt')}) AS {q('LastCreated')}, MAX({done}) AS {q('LastDone')} "
                                         f"FROM {runs} WHERE {span} GROUP BY {q('FlowId')}, {q('FlowName')}, {q('Status')}", args)
            bucket_groups = await db.query(f"SELECT {bucket} AS {q('Bucket')}, {q('Status')}, COUNT(*) AS {q('N')} FROM {runs} WHERE {span} GROUP BY {bucket}, {q('Status')}", args)
            page_sql, page = _paging(db.dialect, PageRequest(1, sample_limit, 0))
            sample = await db.query(f"SELECT {q('FlowId')}, {q('StartedAt')}, {q('CompletedAt')} FROM {runs} WHERE {span} AND {q('Status')} IN ({_marks(len(FINISHED_RUN_STATUSES))}) "
                                    f"AND {q('StartedAt')} IS NOT NULL AND {q('CompletedAt')} IS NOT NULL ORDER BY {q('CompletedAt')} DESC, {q('Id')} DESC{page_sql}",
                                    [*args, *FINISHED_RUN_STATUSES, *page])
            now: Record = {"queued": 0, "running": 0, "waiting": 0, "waitingSince": None}
            for r in now_rows:
                status = str(r["Status"])
                now[status] = _num(r["N"])
                if status == "waiting":
                    now["waitingSince"] = _iso(r["Since"])
            rest = ":00.000Z" if bucket_seconds == 60 else ":00:00.000Z"
            return {
                "flows": {"total": _num(flow_rows[0]["Total"]) if flow_rows else 0, "enabled": _num(flow_rows[0]["EnabledN"]) if flow_rows else 0},
                "now": now,
                "byFlow": [{"flowId": str(r["FlowId"]), "flowName": str(r["FlowName"]), "status": str(r["Status"]), "runs": _num(r["N"]), "lastCreatedAt": _iso(r["LastCreated"]) or "",
                            "lastDoneAt": _iso(r["LastDone"]) or ""} for r in flow_groups],
                "byBucket": [{"at": f"{r['Bucket']}{rest}", "status": str(r["Status"]), "runs": _num(r["N"])} for r in bucket_groups],
                "sample": [{"flowId": str(r["FlowId"]), "startedAt": _iso(r["StartedAt"]) or "", "completedAt": _iso(r["CompletedAt"]) or ""} for r in sample],
            }

        return await self._run(go)

    async def last_failure_codes(self, flow_ids, from_, to):
        codes: dict[str, Optional[str]] = {}
        if not flow_ids:
            return codes

        async def go(db: QdSqlSession, t: Table, q: Quote) -> dict[str, Optional[str]]:
            page_sql, page = _paging(db.dialect, PageRequest(1, 1, 0))
            for flow_id in flow_ids:
                rows = await db.query(f"SELECT {q('ErrorJson')} FROM {t('FlowRuns')} WHERE {q('FlowId')} = ? AND {q('Status')} IN (?, ?) AND {q('CreatedAt')} >= ? AND {q('CreatedAt')} < ? "
                                      f"ORDER BY COALESCE({q('CompletedAt')}, {q('CreatedAt')}) DESC, {q('Id')} DESC{page_sql}", [flow_id, "failed", "timed_out", from_, to, *page])
                if rows:
                    codes[flow_id] = (_json(rows[0]["ErrorJson"], None) or {}).get("code")
            return codes

        return await self._run(go)

    async def request_cancel(self, run_id):
        async def go(db: QdSqlSession, t: Table, q: Quote) -> bool:
            hint, suffix = _lock(db.dialect)
            active = _marks(len(ACTIVE_RUN_STATUSES))
            if not await db.query(f"SELECT {q('Id')} FROM {t('FlowRuns')}{hint} WHERE {q('Id')} = ? AND {q('Status')} IN ({active}){suffix}", [run_id, *ACTIVE_RUN_STATUSES]):
                return False
            await db.query(f"UPDATE {t('FlowRuns')} SET {q('CancelRequested')} = 1 WHERE {q('Id')} = ? AND {q('Status')} IN ({active})", [run_id, *ACTIVE_RUN_STATUSES])
            # A waiting run is claimed at once, whatever its wake time: due since the epoch, so the claim query finds it by its index and never scans the waiting runs for a flag
            await db.query(f"UPDATE {t('FlowRuns')} SET {q('WakeAt')} = ? WHERE {q('Id')} = ? AND {q('Status')} = 'waiting'", [_EPOCH, run_id])
            return True

        return await self._tx(go)

    async def is_cancel_requested(self, run_id):
        async def go(db: QdSqlSession, t: Table, q: Quote) -> bool:
            rows = await db.query(f"SELECT {q('CancelRequested')} FROM {t('FlowRuns')} WHERE {q('Id')} = ?", [run_id])
            return bool(rows) and _flag(rows[0]["CancelRequested"])

        return await self._run(go)

    async def retry_run(self, run_id, state):
        async def go(db: QdSqlSession, t: Table, q: Quote) -> Optional[Record]:
            hint, suffix = _lock(db.dialect)
            retryable = ["failed", "timed_out"]
            if not await db.query(f"SELECT {q('Id')} FROM {t('FlowRuns')}{hint} WHERE {q('Id')} = ? AND {q('Status')} IN (?, ?){suffix}", [run_id, *retryable]):
                return None
            await db.query(
                f"UPDATE {t('FlowRuns')} SET {q('Status')} = 'queued', {q('StateJson')} = ?, {q('OutputJson')} = NULL, {q('ErrorJson')} = NULL, {q('StartedAt')} = NULL, "
                f"{q('CompletedAt')} = NULL, {q('WakeAt')} = NULL, {q('ClaimToken')} = NULL, {q('LeaseUntil')} = NULL, {q('CancelRequested')} = 0 WHERE {q('Id')} = ? AND {q('Status')} IN (?, ?)",
                [_dump(state), run_id, *retryable],
            )
            rows = await db.query(f"SELECT * FROM {t('FlowRuns')} WHERE {q('Id')} = ?", [run_id])
            run = self._run_record(rows[0])
            await self._touch_last_run(db, t, q, run)
            return run

        return await self._tx(go)

    async def list_steps(self, run_id, paging=None):
        async def go(db: QdSqlSession, t: Table, q: Quote) -> Record:
            total = _num((await db.query(f"SELECT COUNT(*) AS {q('N')} FROM {t('FlowRunSteps')} WHERE {q('RunId')} = ?", [run_id]))[0]["N"])
            sql, page = _paging(db.dialect, paging)
            rows = await db.query(f"SELECT * FROM {t('FlowRunSteps')} WHERE {q('RunId')} = ? ORDER BY {q('Seq')}{sql}", [run_id, *page])
            return {"items": [_step_row(r) for r in rows], "total": total}

        return await self._run(go)

    async def steps_with_status(self, run_id, statuses):
        if not statuses:
            return []

        async def go(db: QdSqlSession, t: Table, q: Quote) -> list[Record]:
            rows = await db.query(f"SELECT * FROM {t('FlowRunSteps')} WHERE {q('RunId')} = ? AND {q('Status')} IN ({_marks(len(statuses))}) ORDER BY {q('Seq')}", [run_id, *statuses])
            return [_step_row(r) for r in rows]

        return await self._run(go)

    # -- runs waiting for an event ------------------------------------------------------------------------------------------

    @staticmethod
    def _event_wait(r: Record) -> Record:
        return {"id": str(r["Id"]), "runId": str(r["RunId"]), "stepId": str(r["StepId"]), "tokenId": str(r["TokenId"]), "type": str(r["Type"]),
                "matchJson": str(r["MatchJson"]), "createdAt": str(r["CreatedAt"])}

    async def insert_event_wait(self, row: Record) -> None:
        async def go(db: QdSqlSession, t: Table, q: Quote) -> None:
            # A second row of the same run, step and token replaces the first
            await db.query(f"DELETE FROM {t('FlowEventWaits')} WHERE {q('RunId')} = ? AND {q('StepId')} = ? AND {q('TokenId')} = ?", [row["runId"], row["stepId"], row["tokenId"]])
            await db.query(f"INSERT INTO {t('FlowEventWaits')} ({q('Id')}, {q('RunId')}, {q('StepId')}, {q('TokenId')}, {q('Type')}, {q('MatchJson')}, {q('CreatedAt')}) VALUES (?, ?, ?, ?, ?, ?, ?)",
                           [row["id"], row["runId"], row["stepId"], row["tokenId"], row["type"], row["matchJson"], row["createdAt"]])

        await self._tx(go)

    async def insert_event_waits(self, rows):
        if not rows:
            return
        first = rows[0]

        async def go(db: QdSqlSession, t: Table, q: Quote) -> None:
            await db.query(f"DELETE FROM {t('FlowEventWaits')} WHERE {q('RunId')} = ? AND {q('StepId')} = ? AND {q('TokenId')} = ?", [first["runId"], first["stepId"], first["tokenId"]])
            for row in rows:
                await db.query(f"INSERT INTO {t('FlowEventWaits')} ({q('Id')}, {q('RunId')}, {q('StepId')}, {q('TokenId')}, {q('Type')}, {q('MatchJson')}, {q('CreatedAt')}) VALUES (?, ?, ?, ?, ?, ?, ?)",
                               [row["id"], row["runId"], row["stepId"], row["tokenId"], row["type"], row["matchJson"], row["createdAt"]])

        await self._tx(go)

    async def event_waits_of_types(self, types):
        if not types:
            return []

        async def go(db: QdSqlSession, t: Table, q: Quote) -> list[Record]:
            rows = await db.query(f"SELECT * FROM {t('FlowEventWaits')} WHERE {q('Type')} IN ({_marks(len(types))})", list(types))
            return [self._event_wait(r) for r in rows]

        return await self._tx(go)

    async def event_wait_counts(self, limit):
        async def go(db: QdSqlSession, t: Table, q: Quote) -> list[Record]:
            rows = await db.query(
                f"SELECT r.{q('FlowId')} AS {q('FlowId')}, f.{q('Name')} AS {q('FlowName')}, w.{q('Type')} AS {q('Type')}, COUNT(*) AS {q('N')} FROM {t('FlowEventWaits')} w "
                f"JOIN {t('FlowRuns')} r ON r.{q('Id')} = w.{q('RunId')} JOIN {t('Flows')} f ON f.{q('Id')} = r.{q('FlowId')} GROUP BY r.{q('FlowId')}, f.{q('Name')}, w.{q('Type')}"
            )
            found = [{"flowId": str(r["FlowId"]), "flowName": str(r["FlowName"]), "type": str(r["Type"]), "count": _num(r["N"])} for r in rows]
            return sorted(found, key=lambda c: (c["flowName"], c["type"]))[:limit]

        return await self._tx(go)

    async def delete_event_waits(self, *, ids=None, run_id=None, step_id=None, token_id=None, created_before=None):
        criteria: list[tuple[str, list[Any]]] = []
        if ids:
            criteria.append(("Id", list(ids)))
        if run_id is not None:
            criteria.append(("RunId", [run_id]))
        if created_before is not None:
            criteria.append(("CreatedAt", [created_before]))

        async def go(db: QdSqlSession, t: Table, q: Quote) -> int:
            gone: set[str] = set()
            for column, params in criteria:
                where = f"{q(column)} IN ({_marks(len(params))})" if column == "Id" else (f"{q(column)} < ?" if column == "CreatedAt" else f"{q(column)} = ?")
                if column == "RunId":
                    if step_id is not None:
                        where += f" AND {q('StepId')} = ?"
                        params = [*params, step_id]
                    if token_id is not None:
                        where += f" AND {q('TokenId')} = ?"
                        params = [*params, token_id]
                found = await db.query(f"SELECT {q('Id')} FROM {t('FlowEventWaits')} WHERE {where}", params)
                gone.update(str(r["Id"]) for r in found)
                await db.query(f"DELETE FROM {t('FlowEventWaits')} WHERE {where}", params)
            return len(gone)

        return await self._tx(go)

    async def prune_runs(self, before, batch_size=PRUNE_BATCH_SIZE):
        removed = 0
        while True:
            async def go(db: QdSqlSession, t: Table, q: Quote) -> int:
                sql, page = _paging(db.dialect, PageRequest(1, batch_size, 0))
                rows = await db.query(
                    f"SELECT {q('Id')} FROM {t('FlowRuns')} WHERE {q('Status')} IN ({_marks(len(FINISHED_RUN_STATUSES))}) AND {q('CompletedAt')} < ? ORDER BY {q('CompletedAt')}{sql}",
                    [*FINISHED_RUN_STATUSES, before, *page],
                )
                if not rows:
                    return 0
                ids = [str(r["Id"]) for r in rows]
                await db.query(f"DELETE FROM {t('FlowRunSteps')} WHERE {q('RunId')} IN ({_marks(len(ids))})", ids)
                await self._delete_tasks_of(db, t, q, _marks(len(ids)), ids)
                await db.query(f"DELETE FROM {t('FlowEventWaits')} WHERE {q('RunId')} IN ({_marks(len(ids))})", ids)
                await db.query(f"DELETE FROM {t('FlowRuns')} WHERE {q('Id')} IN ({_marks(len(ids))})", ids)
                return len(ids)

            batch = await self._tx(go)
            removed += batch
            if batch < batch_size:
                return removed
