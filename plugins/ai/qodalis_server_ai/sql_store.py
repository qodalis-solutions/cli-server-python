"""The AI data in a database (PostgreSQL, MySQL, SQL Server, SQLite) through the databases plugin's connection: the tables ``QdAiConversations``,
``QdAiMessages``, ``QdAiApprovals``, ``QdAiEvents`` and ``QdAiUsage``, created by the migration source ``qd-ai``.  The same tables and columns as the
Node server's, so both servers read each other's rows.  Dates are ISO 8601 UTC text, documents JSON text."""

from __future__ import annotations

import asyncio
import json
import uuid
from typing import Any, Callable, Optional

from qodalis_server_abstractions import QdTableNameOptions, qd_table_name
from qodalis_server_databases import CodeSource, QdMigration, code_source, quote_ident, quote_table, table_exists
from qodalis_server_databases.connection import QdSqlConnection, QdSqlSession
from qodalis_server_databases.dialects import TRANSACTION
from qodalis_server_databases.runner import QdMigrationDatabaseOptions, QdMigrationRunner, QdMigrationRunOptions

from .safe_json import dumps as safe_dumps
from .model import billable_tokens
from .store import (
    AiApprovalStore, AiConversationStore, AiEventStore, AiMessageStore, AiStore, AiUsageStore, PageRequest, Record,
)

#: The migration source of the ai tables.
AI_MIGRATION_SOURCE = "qd-ai"
#: Base names of the tables; the full name is the prefix (default ``Qd``) + ``Ai`` + this: ``QdAiConversations``, ...
AI_TABLES = ("Conversations", "Messages", "Approvals", "Events", "Usage")

_TYPES = {
    "postgres": {"key": "varchar(64)", "short": "varchar(64)", "name": "varchar(200)", "title": "varchar(1200)", "long": "text", "time": "varchar(30)", "int": "integer", "big": "bigint", "float": "double precision"},
    "mysql": {"key": "varchar(64)", "short": "varchar(64)", "name": "varchar(200)", "title": "varchar(1200)", "long": "longtext", "time": "varchar(30)", "int": "int", "big": "bigint", "float": "double"},
    "mssql": {"key": "nvarchar(64)", "short": "nvarchar(64)", "name": "nvarchar(200)", "title": "nvarchar(1200)", "long": "nvarchar(max)", "time": "varchar(30)", "int": "int", "big": "bigint", "float": "float"},
    "sqlite": {"key": "TEXT", "short": "TEXT", "name": "TEXT", "title": "TEXT", "long": "TEXT", "time": "TEXT", "int": "INTEGER", "big": "INTEGER", "float": "REAL"},
}
LIVE = ("running", "waiting_approval", "restarting")
_INSERT_ATTEMPTS = 5


def table_names(table_prefix: Optional[str] = None, schema: Optional[str] = None, tables: Optional[dict[str, str]] = None) -> dict[str, str]:
    options = QdTableNameOptions(table_prefix=table_prefix, tables=dict(tables or {}), schema=schema)
    return {base: qd_table_name(f"Ai{base}", options) for base in AI_TABLES}


async def _index_exists(db: QdSqlSession, table: str, index: str, schema: Optional[str]) -> bool:
    d = db.dialect
    if d == "postgres":
        rows = await db.query("SELECT 1 FROM pg_indexes WHERE indexname = ? AND tablename = ? AND schemaname = COALESCE(?, current_schema())", [index, table, schema])
    elif d == "mysql":
        rows = await db.query("SELECT 1 FROM information_schema.statistics WHERE table_schema = DATABASE() AND table_name = ? AND index_name = ?", [table, index])
    elif d == "mssql":
        rows = await db.query(
            "SELECT 1 AS x FROM sys.indexes i JOIN sys.tables t ON t.object_id = i.object_id JOIN sys.schemas s ON s.schema_id = t.schema_id "
            "WHERE i.name = ? AND t.name = ? AND s.name = COALESCE(?, SCHEMA_NAME())", [index, table, schema])
    else:
        rows = await db.query("SELECT 1 FROM sqlite_master WHERE type = 'index' AND name = ? AND tbl_name = ?", [index, table])
    return len(rows) > 0


def ai_migrations(table_prefix: Optional[str] = None, schema: Optional[str] = None, tables: Optional[dict[str, str]] = None) -> CodeSource:
    """The ai tables as migrations (source ``qd-ai``: ``1`` the five tables)."""
    names = table_names(table_prefix, schema, tables)

    async def up(db: QdSqlSession) -> None:
        d = db.dialect
        t = _TYPES[d]

        def q(name: str) -> str:
            return quote_ident(d, name)

        def col(name: str, kind: str, null: bool = False) -> str:
            return f"{q(name)} {t[kind]} {'NULL' if null else 'NOT NULL'}"

        async def create(base: str, columns: list[str], primary_key: list[str], indexes: Optional[list[tuple[str, list[str]]]] = None) -> None:
            # A table and its indexes one by one: a run that stopped halfway is completed by the next
            table = names[base]
            if not await table_exists(db, table, schema):
                pk = f"CONSTRAINT {q('PK_' + table)} PRIMARY KEY ({', '.join(q(k) for k in primary_key)})"
                await db.exec(f"CREATE TABLE {quote_table(d, table, schema)} ({', '.join(columns + [pk])})")
            for name, on in indexes or []:
                index = f"IX_{table}_{name}"
                if not await _index_exists(db, table, index, schema):
                    await db.exec(f"CREATE INDEX {q(index)} ON {quote_table(d, table, schema)} ({', '.join(q(c) for c in on)})")

        await create("Conversations", [
            col("Id", "key"), col("UserId", "key"), col("UserName", "name"), col("Title", "title"), col("Status", "short"), col("Auth", "long"), col("OwnerId", "key", True), col("LeaseUntil", "time", True),
            col("ProviderType", "short"), col("Model", "name"), col("Grants", "long"), col("LoadedTools", "long"), col("Summary", "long", True), col("SummaryUpTo", "int", True), col("LastSeq", "int"),
            col("InputTokens", "big"), col("OutputTokens", "big"), col("CacheReadTokens", "big"), col("CacheWriteTokens", "big"), col("CreatedAt", "time"), col("UpdatedAt", "time"),
        ], ["Id"], [("UserId_UpdatedAt", ["UserId", "UpdatedAt"]), ("Status_LeaseUntil", ["Status", "LeaseUntil"]), ("UpdatedAt", ["UpdatedAt"])])
        await create("Messages", [
            col("ConversationId", "key"), col("Position", "int"), col("Id", "key"), col("Role", "short"), col("Parts", "long"), col("Result", "long", True), col("ProviderData", "long", True),
            col("Context", "long", True), col("CreatedAt", "time"),
        ], ["ConversationId", "Position"], [("Id", ["Id"])])
        await create("Approvals", [
            col("Id", "key"), col("ConversationId", "key"), col("CallId", "name"), col("Tool", "name"), col("Args", "long"), col("ArgsHash", "short"), col("Class", "short"), col("Preview", "long", True),
            col("Status", "short"), col("Scope", "short", True), col("Reason", "long", True), col("DecidedBy", "key", True), col("DecidedAt", "time", True), col("CreatedAt", "time"),
        ], ["Id"], [("ConversationId_Status", ["ConversationId", "Status"])])
        await create("Events", [col("ConversationId", "key"), col("Seq", "int"), col("Type", "short"), col("Data", "long"), col("At", "time")], ["ConversationId", "Seq"], [("At", ["At"])])
        await create("Usage", [
            col("Id", "key"), col("UserId", "key"), col("ConversationId", "key", True), col("Purpose", "short"), col("ProviderType", "short"), col("Model", "name"), col("Input", "big"), col("Output", "big"),
            col("CacheRead", "big"), col("CacheWrite", "big"), col("Billable", "big"), col("Cost", "float", True), col("Day", "short"), col("At", "time"),
        ], ["Id"], [("UserId_At", ["UserId", "At"]), ("At", ["At"])])

    async def down(db: QdSqlSession) -> None:
        for base in reversed(AI_TABLES):
            if await table_exists(db, names[base], schema):
                await db.exec(f"DROP TABLE {quote_table(db.dialect, names[base], schema)}")

    return code_source(AI_MIGRATION_SOURCE, [QdMigration(id="1", name="ai tables", up=up, down=down)]).owning(names.values())


class _Ctx:
    def __init__(self, db: QdSqlSession, names: dict[str, str], schema: Optional[str]) -> None:
        self.db = db
        self._names = names
        self._schema = schema

    def t(self, base: str) -> str:
        return quote_table(self.db.dialect, self._names[base], self._schema)

    def q(self, name: str) -> str:
        return quote_ident(self.db.dialect, name)


def _s(v: Any) -> Optional[str]:
    return None if v is None else str(v)


def _n(v: Any) -> int:
    try:
        return int(v or 0)
    except (TypeError, ValueError):
        return 0


def _text(v: Any) -> Optional[str]:
    return None if v is None else safe_dumps(v)


def _parse(v: Any, fallback: Any) -> Any:
    try:
        return fallback if v is None else json.loads(str(v))
    except ValueError:
        return fallback


def _marks(n: int) -> str:
    return ", ".join("?" for _ in range(n))


def _like_escape(value: str) -> str:
    """``!`` is the escape character in every dialect (a backslash is one in some and a literal in others); ``[`` too, for SQL Server."""
    return "".join("!" + c if c in "!%_[" else c for c in value)


def _chunks(items: list[Any], size: int = 400) -> list[list[Any]]:
    return [items[i:i + size] for i in range(0, len(items), size)]


def _paging(dialect: str, paging: PageRequest) -> tuple[str, list[int]]:
    if dialect == "mssql":
        return " OFFSET ? ROWS FETCH NEXT ? ROWS ONLY", [paging.skip, paging.size]
    return " LIMIT ? OFFSET ?", [paging.size, paging.skip]


def _lock(dialect: str) -> tuple[str, str]:
    """A row lock for a statement that reads before it writes (SQLite serializes writers): ``(hint, suffix)``."""
    return (" WITH (UPDLOCK, HOLDLOCK)" if dialect == "mssql" else "", " FOR UPDATE" if dialect in ("postgres", "mysql") else "")


_CONVERSATION_COLUMNS = {
    "userId": "UserId", "userName": "UserName", "title": "Title", "status": "Status", "ownerId": "OwnerId", "leaseUntil": "LeaseUntil", "providerType": "ProviderType", "model": "Model",
    "summary": "Summary", "summaryUpTo": "SummaryUpTo", "lastSeq": "LastSeq", "createdAt": "CreatedAt", "updatedAt": "UpdatedAt",
}


def _conversation(r: Record) -> Record:
    out: Record = {
        "id": str(r["Id"]), "userId": str(r["UserId"]), "userName": str(r["UserName"]), "title": str(r["Title"]), "status": str(r["Status"]), "auth": _parse(r["Auth"], {}),
        "providerType": str(r["ProviderType"]), "model": str(r["Model"]), "grants": _parse(r["Grants"], []), "loadedTools": _parse(r["LoadedTools"], []), "lastSeq": _n(r["LastSeq"]),
        "tokens": {"input": _n(r["InputTokens"]), "output": _n(r["OutputTokens"]), "cacheRead": _n(r["CacheReadTokens"]), "cacheWrite": _n(r["CacheWriteTokens"])},
        "createdAt": str(r["CreatedAt"]), "updatedAt": str(r["UpdatedAt"]),
    }
    if r["OwnerId"] is not None:
        out["ownerId"] = str(r["OwnerId"])
    if r["LeaseUntil"] is not None:
        out["leaseUntil"] = str(r["LeaseUntil"])
    if r["Summary"] is not None:
        out["summary"] = str(r["Summary"])
    if r["SummaryUpTo"] is not None:
        out["summaryUpTo"] = _n(r["SummaryUpTo"])
    return out


def _conversation_fields(c: Record) -> list[tuple[str, Any]]:
    """The columns and values of the fields of a conversation that are present (``None``: write NULL)."""
    out: list[tuple[str, Any]] = []
    for key, value in c.items():
        if key in _CONVERSATION_COLUMNS:
            out.append((_CONVERSATION_COLUMNS[key], value))
        elif key == "auth":
            out.append(("Auth", _text(value)))
        elif key == "grants":
            out.append(("Grants", _text(value)))
        elif key == "loadedTools":
            out.append(("LoadedTools", _text(value)))
        elif key == "tokens":
            out += [("InputTokens", value["input"]), ("OutputTokens", value["output"]), ("CacheReadTokens", value["cacheRead"]), ("CacheWriteTokens", value["cacheWrite"])]
    return out


def _message(r: Record) -> Record:
    out: Record = {"id": str(r["Id"]), "conversationId": str(r["ConversationId"]), "index": _n(r["Position"]), "role": str(r["Role"]), "parts": _parse(r["Parts"], []), "createdAt": str(r["CreatedAt"])}
    if r["Result"] is not None:
        out["result"] = _parse(r["Result"], None)
    if r["ProviderData"] is not None:
        out["providerData"] = _parse(r["ProviderData"], None)
    if r["Context"] is not None:
        out["context"] = _parse(r["Context"], None)
    return out


def _approval(r: Record) -> Record:
    out: Record = {"id": str(r["Id"]), "conversationId": str(r["ConversationId"]), "callId": str(r["CallId"]), "tool": str(r["Tool"]), "args": _parse(r["Args"], {}),
                   "argsHash": str(r["ArgsHash"]), "class": str(r["Class"]), "status": str(r["Status"])}
    if r["Preview"] is not None:
        out["preview"] = _parse(r["Preview"], [])
    for key, column in (("scope", "Scope"), ("reason", "Reason"), ("decidedBy", "DecidedBy"), ("decidedAt", "DecidedAt")):
        if r[column] is not None:
            out[key] = str(r[column])
    return out


def _totals(r: Record) -> Record:
    return {"input": _n(r["Input"]), "output": _n(r["Output"]), "cacheRead": _n(r["CacheRead"]), "cacheWrite": _n(r["CacheWrite"]), "billable": _n(r["Billable"]),
            "cost": None if r["Cost"] is None else float(r["Cost"])}


def _sums(q: Callable[[str], str]) -> str:
    return ", ".join(f"SUM({q(c)}) AS {q(c)}" for c in ("Input", "Output", "CacheRead", "CacheWrite", "Billable", "Cost"))


class SqlAiStore(AiStore):
    """:meth:`ready` applies the migration source ``qd-ai`` (or let the databases plugin apply it: ``store.migration_source``).  ``history``: the
    migration history tables when they are not named like the ai tables (``{table_prefix, schema, tables}``)."""

    kind = "sql"

    def __init__(self, connection: QdSqlConnection, table_prefix: Optional[str] = None, schema: Optional[str] = None, tables: Optional[dict[str, str]] = None,
                 history: Optional[dict[str, Any]] = None, runner: Optional[QdMigrationRunner] = None) -> None:
        self.connection = connection
        self.schema = schema
        self.names = table_names(table_prefix, schema, tables)
        self.migration_source = ai_migrations(table_prefix, schema, tables)
        self._runner = runner
        self._history = history if history is not None else {"table_prefix": table_prefix, "schema": schema, "tables": tables}
        self._ready = False
        self._lock: Optional[asyncio.Lock] = None
        self.conversations = _Conversations(self)
        self.messages = _Messages(self)
        self.approvals = _Approvals(self)
        self.events = _Events(self)
        self.usage = _Usage(self)

    async def ready(self) -> None:
        if self._ready:
            return
        if self._lock is None:
            self._lock = asyncio.Lock()
        async with self._lock:
            if self._ready:
                return
            for attempt in range(1, _INSERT_ATTEMPTS + 1):
                if self._runner is None:
                    h = self._history
                    runner = QdMigrationRunner("ai", QdMigrationDatabaseOptions(self.connection, table_prefix=h.get("table_prefix"), schema=h.get("schema"), tables=dict(h.get("tables") or {})))
                else:
                    runner = QdMigrationRunner(self._runner.name, self._runner.options)
                runner.add_source(self.migration_source)
                run = await runner.up(QdMigrationRunOptions(trigger="startup", wait=True))
                if getattr(run, "status", None) != "failed":
                    self._ready = True
                    return
                # SQL Server may pick one of several starting copies as the victim of a deadlock; the steps are idempotent, so the run is repeated
                if attempt >= _INSERT_ATTEMPTS or "deadlock" not in str(getattr(run, "error", "")).lower():
                    raise RuntimeError(f"ai schema: {getattr(run, 'error', '')}")
                await asyncio.sleep(0.2 * attempt)

    async def close(self) -> None:
        return None

    async def session(self, fn: Callable[[_Ctx], Any]) -> Any:
        await self.ready()
        async with self.connection.session() as db:
            return await fn(_Ctx(db, self.names, self.schema))

    async def tx(self, fn: Callable[[_Ctx], Any]) -> Any:
        async def inner(c: _Ctx) -> Any:
            tx = TRANSACTION[c.db.dialect]
            await c.db.exec(tx["begin"])
            try:
                result = await fn(c)
                await c.db.exec(tx["commit"])
                return result
            except BaseException:
                try:
                    await c.db.exec(tx["rollback"])
                except Exception:  # noqa: BLE001 - the original error wins
                    pass
                raise

        return await self.session(inner)

    async def numbered(self, fn: Callable[[_Ctx], Any]) -> Any:
        """A write that takes the next number of a sequence: two writers that took the same one meet in the key, and the loser takes the next."""
        from .db_errors import is_unique_violation

        for attempt in range(1, _INSERT_ATTEMPTS + 1):
            try:
                return await self.tx(fn)
            except Exception as err:  # noqa: BLE001
                if attempt >= _INSERT_ATTEMPTS or not is_unique_violation(err):
                    raise


async def _remove_conversations(c: _Ctx, ids: list[str]) -> None:
    for part in _chunks(ids):
        for base in ("Messages", "Approvals", "Events"):
            await c.db.query(f"DELETE FROM {c.t(base)} WHERE {c.q('ConversationId')} IN ({_marks(len(part))})", part)
        await c.db.query(f"DELETE FROM {c.t('Conversations')} WHERE {c.q('Id')} IN ({_marks(len(part))})", part)


class _Conversations(AiConversationStore):
    def __init__(self, s: SqlAiStore) -> None:
        self.s = s

    async def create(self, conversation: Record) -> None:
        async def go(c: _Ctx) -> None:
            fields = _conversation_fields({**conversation, "ownerId": conversation.get("ownerId"), "leaseUntil": conversation.get("leaseUntil"), "summary": conversation.get("summary"),
                                           "summaryUpTo": conversation.get("summaryUpTo")})
            fields.insert(0, ("Id", conversation["id"]))
            await c.db.query(f"INSERT INTO {c.t('Conversations')} ({', '.join(c.q(n) for n, _ in fields)}) VALUES ({_marks(len(fields))})", [v for _, v in fields])

        await self.s.tx(go)

    async def get(self, id: str) -> Optional[Record]:  # noqa: A002
        async def go(c: _Ctx) -> Optional[Record]:
            rows = await c.db.query(f"SELECT * FROM {c.t('Conversations')} WHERE {c.q('Id')} = ?", [id])
            return _conversation(rows[0]) if rows else None

        return await self.s.session(go)

    async def update(self, id: str, patch: Record, expect: Optional[dict[str, Any]] = None) -> bool:  # noqa: A002
        async def go(c: _Ctx) -> bool:
            hint, suffix = _lock(c.db.dialect)
            # Read under a lock with the expectation: a status or an owner changed meanwhile writes nothing
            rows = await c.db.query(f"SELECT {c.q('Status')}, {c.q('OwnerId')} FROM {c.t('Conversations')}{hint} WHERE {c.q('Id')} = ?{suffix}", [id])
            if not rows:
                return False
            if expect and expect.get("status") is not None and str(rows[0]["Status"]) != expect["status"]:
                return False
            if expect and "ownerId" in expect and _s(rows[0]["OwnerId"]) != expect["ownerId"]:
                return False
            fields = _conversation_fields(patch)
            if fields:
                await c.db.query(f"UPDATE {c.t('Conversations')} SET {', '.join(f'{c.q(n)} = ?' for n, _ in fields)} WHERE {c.q('Id')} = ?", [v for _, v in fields] + [id])
            return True

        return await self.s.tx(go)

    async def list(self, user_id: str, paging: PageRequest, q: Optional[str] = None) -> dict[str, Any]:
        async def go(c: _Ctx) -> dict[str, Any]:
            needle = (q or "").strip().lower()
            where = f"{c.q('UserId')} = ?" + (f" AND LOWER({c.q('Title')}) LIKE ? ESCAPE '!'" if needle else "")
            params: list[Any] = [user_id, f"%{_like_escape(needle)}%"] if needle else [user_id]
            total = _n((await c.db.query(f"SELECT COUNT(*) AS n FROM {c.t('Conversations')} WHERE {where}", params))[0]["n"])
            page_sql, page_params = _paging(c.db.dialect, paging)
            rows = await c.db.query(f"SELECT * FROM {c.t('Conversations')} WHERE {where} ORDER BY {c.q('UpdatedAt')} DESC, {c.q('Id')} DESC{page_sql}", params + page_params)
            return {"items": [_conversation(r) for r in rows], "total": total}

        return await self.s.session(go)

    async def delete(self, id: str) -> bool:  # noqa: A002
        async def go(c: _Ctx) -> bool:
            exists = len(await c.db.query(f"SELECT {c.q('Id')} FROM {c.t('Conversations')} WHERE {c.q('Id')} = ?", [id])) > 0
            if exists:
                await _remove_conversations(c, [id])
            return exists

        return await self.s.tx(go)

    async def take_over_candidates(self, now: str) -> list[Record]:
        async def go(c: _Ctx) -> list[Record]:
            rows = await c.db.query(f"SELECT * FROM {c.t('Conversations')} WHERE {c.q('Status')} IN ('running', 'restarting') AND {c.q('LeaseUntil')} < ? ORDER BY {c.q('LeaseUntil')}, {c.q('Id')}", [now])
            return [_conversation(r) for r in rows]

        return await self.s.session(go)

    async def delete_older_than(self, before: str) -> int:
        async def go(c: _Ctx) -> int:
            rows = await c.db.query(f"SELECT {c.q('Id')} FROM {c.t('Conversations')} WHERE {c.q('Status')} NOT IN ({_marks(len(LIVE))}) AND {c.q('UpdatedAt')} < ?", [*LIVE, before])
            ids = [str(r["Id"]) for r in rows]
            await _remove_conversations(c, ids)
            return len(ids)

        return await self.s.tx(go)

    async def delete_for_user(self, user_id: str) -> int:
        async def go(c: _Ctx) -> int:
            rows = await c.db.query(f"SELECT {c.q('Id')} FROM {c.t('Conversations')} WHERE {c.q('UserId')} = ?", [user_id])
            ids = [str(r["Id"]) for r in rows]
            await _remove_conversations(c, ids)
            return len(ids)

        return await self.s.tx(go)

    async def latest_user_names(self, user_ids: list[str]) -> dict[str, str]:
        async def go(c: _Ctx) -> dict[str, str]:
            names: dict[str, str] = {}
            if not user_ids:
                return names
            rows = await c.db.query(
                f"SELECT {c.q('UserId')}, {c.q('UserName')} FROM {c.t('Conversations')} WHERE {c.q('UserId')} IN ({_marks(len(user_ids))}) "
                f"ORDER BY {c.q('UpdatedAt')} DESC, {c.q('Id')} DESC", list(user_ids))
            for r in rows:
                uid = str(r["UserId"])
                if uid not in names and r["UserName"]:
                    names[uid] = str(r["UserName"])
            return names

        return await self.s.session(go)


class _Messages(AiMessageStore):
    def __init__(self, s: SqlAiStore) -> None:
        self.s = s

    async def append(self, message: Record) -> Record:
        async def go(c: _Ctx) -> Record:
            q, t = c.q, c.t
            top = (await c.db.query(f"SELECT MAX({q('Position')}) AS p FROM {t('Messages')} WHERE {q('ConversationId')} = ?", [message["conversationId"]]))[0]["p"]
            index = 0 if top is None else _n(top) + 1
            columns = ["ConversationId", "Position", "Id", "Role", "Parts", "Result", "ProviderData", "Context", "CreatedAt"]
            await c.db.query(f"INSERT INTO {t('Messages')} ({', '.join(q(n) for n in columns)}) VALUES ({_marks(9)})", [
                message["conversationId"], index, message["id"], message["role"], _text(message["parts"]), _text(message.get("result")), _text(message.get("providerData")),
                _text(message.get("context")), message["createdAt"],
            ])
            return {**message, "index": index}

        return await self.s.numbered(go)

    async def list(self, conversation_id: str, paging: PageRequest) -> dict[str, Any]:
        async def go(c: _Ctx) -> dict[str, Any]:
            total = _n((await c.db.query(f"SELECT COUNT(*) AS n FROM {c.t('Messages')} WHERE {c.q('ConversationId')} = ?", [conversation_id]))[0]["n"])
            page_sql, page_params = _paging(c.db.dialect, paging)
            rows = await c.db.query(f"SELECT * FROM {c.t('Messages')} WHERE {c.q('ConversationId')} = ? ORDER BY {c.q('Position')}{page_sql}", [conversation_id, *page_params])
            return {"items": [_message(r) for r in rows], "total": total}

        return await self.s.session(go)

    async def all(self, conversation_id: str) -> list[Record]:
        async def go(c: _Ctx) -> list[Record]:
            return [_message(r) for r in await c.db.query(f"SELECT * FROM {c.t('Messages')} WHERE {c.q('ConversationId')} = ? ORDER BY {c.q('Position')}", [conversation_id])]

        return await self.s.session(go)


class _Approvals(AiApprovalStore):
    def __init__(self, s: SqlAiStore) -> None:
        self.s = s

    async def create(self, approval: Record) -> None:
        from datetime import datetime, timezone

        async def go(c: _Ctx) -> None:
            columns = ["Id", "ConversationId", "CallId", "Tool", "Args", "ArgsHash", "Class", "Preview", "Status", "Scope", "Reason", "DecidedBy", "DecidedAt", "CreatedAt"]
            a = approval
            await c.db.query(f"INSERT INTO {c.t('Approvals')} ({', '.join(c.q(n) for n in columns)}) VALUES ({_marks(len(columns))})", [
                a["id"], a["conversationId"], a["callId"], a["tool"], _text(a["args"]), a["argsHash"], a["class"], _text(a.get("preview")), a["status"], a.get("scope"), a.get("reason"),
                a.get("decidedBy"), a.get("decidedAt"), datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z"),
            ])

        await self.s.tx(go)

    async def get(self, id: str) -> Optional[Record]:  # noqa: A002
        async def go(c: _Ctx) -> Optional[Record]:
            rows = await c.db.query(f"SELECT * FROM {c.t('Approvals')} WHERE {c.q('Id')} = ?", [id])
            return _approval(rows[0]) if rows else None

        return await self.s.session(go)

    async def decide(self, id: str, decision: Record) -> bool:  # noqa: A002
        async def go(c: _Ctx) -> bool:
            q, t = c.q, c.t
            hint, suffix = _lock(c.db.dialect)
            # Read under a lock with the condition: of two decisions only the first finds the approval pending
            rows = await c.db.query(f"SELECT {q('Id')} FROM {t('Approvals')}{hint} WHERE {q('Id')} = ? AND {q('Status')} = 'pending'{suffix}", [id])
            if not rows:
                return False
            fields: list[tuple[str, Any]] = [("Status", decision["status"]), ("DecidedBy", decision["decidedBy"]), ("DecidedAt", decision["decidedAt"])]
            if decision.get("scope") is not None:
                fields.append(("Scope", decision["scope"]))
            if decision.get("reason") is not None:
                fields.append(("Reason", decision["reason"]))
            if decision.get("args") is not None:
                fields.append(("Args", _text(decision["args"])))
            if decision.get("argsHash") is not None:
                fields.append(("ArgsHash", decision["argsHash"]))
            if decision.get("class") is not None:
                fields.append(("Class", decision["class"]))
            await c.db.query(f"UPDATE {t('Approvals')} SET {', '.join(f'{q(n)} = ?' for n, _ in fields)} WHERE {q('Id')} = ? AND {q('Status')} = 'pending'", [v for _, v in fields] + [id])
            return True

        return await self.s.tx(go)

    async def pending(self, conversation_id: str) -> list[Record]:
        async def go(c: _Ctx) -> list[Record]:
            rows = await c.db.query(f"SELECT * FROM {c.t('Approvals')} WHERE {c.q('ConversationId')} = ? AND {c.q('Status')} = 'pending' ORDER BY {c.q('CreatedAt')}, {c.q('Id')}", [conversation_id])
            return [_approval(r) for r in rows]

        return await self.s.session(go)

    async def list(self, conversation_id: str) -> list[Record]:
        async def go(c: _Ctx) -> list[Record]:
            rows = await c.db.query(f"SELECT * FROM {c.t('Approvals')} WHERE {c.q('ConversationId')} = ? ORDER BY {c.q('CreatedAt')}, {c.q('Id')}", [conversation_id])
            return [_approval(r) for r in rows]

        return await self.s.session(go)

    async def expire_approved(self, conversation_id: str, call_ids: list[str]) -> int:
        async def go(c: _Ctx) -> int:
            if not call_ids:
                return 0
            where = f"{c.q('ConversationId')} = ? AND {c.q('Status')} = 'approved' AND {c.q('CallId')} IN ({_marks(len(call_ids))})"
            count = _n((await c.db.query(f"SELECT COUNT(*) AS n FROM {c.t('Approvals')} WHERE {where}", [conversation_id, *call_ids]))[0]["n"])
            if count:
                await c.db.query(f"UPDATE {c.t('Approvals')} SET {c.q('Status')} = 'expired' WHERE {where}", [conversation_id, *call_ids])
            return count

        return await self.s.tx(go)

    async def expire(self, conversation_id: str) -> int:
        async def go(c: _Ctx) -> int:
            where = f"{c.q('ConversationId')} = ? AND {c.q('Status')} = 'pending'"
            count = _n((await c.db.query(f"SELECT COUNT(*) AS n FROM {c.t('Approvals')} WHERE {where}", [conversation_id]))[0]["n"])
            if count:
                await c.db.query(f"UPDATE {c.t('Approvals')} SET {c.q('Status')} = 'expired' WHERE {where}", [conversation_id])
            return count

        return await self.s.tx(go)


class _Events(AiEventStore):
    def __init__(self, s: SqlAiStore) -> None:
        self.s = s

    async def append(self, conversation_id: str, type: str, data: Any) -> int:  # noqa: A002
        from datetime import datetime, timezone

        async def go(c: _Ctx) -> int:
            q, t = c.q, c.t
            hint, suffix = _lock(c.db.dialect)
            # The conversation's row is the lock the writers of its events queue on; without one the key settles it
            conv = await c.db.query(f"SELECT {q('LastSeq')} FROM {t('Conversations')}{hint} WHERE {q('Id')} = ?{suffix}", [conversation_id])
            top = (await c.db.query(f"SELECT MAX({q('Seq')}) AS s FROM {t('Events')} WHERE {q('ConversationId')} = ?", [conversation_id]))[0]["s"]
            seq = max(_n(top), _n(conv[0]["LastSeq"]) if conv else 0) + 1
            columns = ["ConversationId", "Seq", "Type", "Data", "At"]
            at = datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
            await c.db.query(f"INSERT INTO {t('Events')} ({', '.join(q(n) for n in columns)}) VALUES ({_marks(5)})", [conversation_id, seq, type, json.dumps(data, separators=(",", ":"), ensure_ascii=False), at])
            if conv:
                await c.db.query(f"UPDATE {t('Conversations')} SET {q('LastSeq')} = ? WHERE {q('Id')} = ? AND {q('LastSeq')} < ?", [seq, conversation_id, seq])
            return seq

        return await self.s.numbered(go)

    async def after(self, conversation_id: str, seq: int, limit: int) -> list[Record]:
        async def go(c: _Ctx) -> list[Record]:
            page_sql, page_params = _paging(c.db.dialect, PageRequest(1, limit, 0))
            rows = await c.db.query(f"SELECT * FROM {c.t('Events')} WHERE {c.q('ConversationId')} = ? AND {c.q('Seq')} > ? ORDER BY {c.q('Seq')}{page_sql}", [conversation_id, seq, *page_params])
            return [{"conversationId": str(r["ConversationId"]), "seq": _n(r["Seq"]), "type": str(r["Type"]), "data": _parse(r["Data"], None), "at": str(r["At"])} for r in rows]

        return await self.s.session(go)

    async def prune(self, before: str) -> int:
        async def go(c: _Ctx) -> int:
            where = f"{c.q('At')} < ? AND {c.q('ConversationId')} NOT IN (SELECT {c.q('Id')} FROM {c.t('Conversations')} WHERE {c.q('Status')} IN ({_marks(len(LIVE))}))"
            params = [before, *LIVE]
            count = _n((await c.db.query(f"SELECT COUNT(*) AS n FROM {c.t('Events')} WHERE {where}", params))[0]["n"])
            if count:
                await c.db.query(f"DELETE FROM {c.t('Events')} WHERE {where}", params)
            return count

        return await self.s.tx(go)


class _Usage(AiUsageStore):
    def __init__(self, s: SqlAiStore) -> None:
        self.s = s

    async def add(self, row: Record) -> None:
        async def go(c: _Ctx) -> None:
            columns = ["Id", "UserId", "ConversationId", "Purpose", "ProviderType", "Model", "Input", "Output", "CacheRead", "CacheWrite", "Billable", "Cost", "Day", "At"]
            await c.db.query(f"INSERT INTO {c.t('Usage')} ({', '.join(c.q(n) for n in columns)}) VALUES ({_marks(len(columns))})", [
                str(uuid.uuid4()), row["userId"], row.get("conversationId"), row["purpose"], row["providerType"], row["model"], row["input"], row["output"], row["cacheRead"], row["cacheWrite"],
                billable_tokens(row), row.get("cost"), row["at"][:10], row["at"],
            ])

        await self.s.tx(go)

    async def sum_billable(self, user_id: Optional[str], from_: str, to: str) -> int:
        async def go(c: _Ctx) -> int:
            who = "" if user_id is None else f"{c.q('UserId')} = ? AND "
            rows = await c.db.query(f"SELECT SUM({c.q('Billable')}) AS n FROM {c.t('Usage')} WHERE {who}{c.q('At')} >= ? AND {c.q('At')} < ?", ([] if user_id is None else [user_id]) + [from_, to])
            return _n(rows[0]["n"]) if rows else 0

        return await self.s.session(go)

    async def by_day(self, user_id: str, from_: str, to: str) -> list[Record]:
        async def go(c: _Ctx) -> list[Record]:
            rows = await c.db.query(f"SELECT {c.q('Day')}, {_sums(c.q)} FROM {c.t('Usage')} WHERE {c.q('UserId')} = ? AND {c.q('At')} >= ? AND {c.q('At')} < ? GROUP BY {c.q('Day')} ORDER BY {c.q('Day')}",
                                    [user_id, from_, to])
            return [{"day": str(r["Day"]), **_totals(r)} for r in rows]

        return await self.s.session(go)

    async def by_day_model(self, user_id: Optional[str], from_: str, to: str) -> list[Record]:
        async def go(c: _Ctx) -> list[Record]:
            who = "" if user_id is None else f"{c.q('UserId')} = ? AND "
            rows = await c.db.query(
                f"SELECT {c.q('Day')}, {c.q('Model')}, {_sums(c.q)} FROM {c.t('Usage')} WHERE {who}{c.q('At')} >= ? AND {c.q('At')} < ? GROUP BY {c.q('Day')}, {c.q('Model')} "
                f"ORDER BY {c.q('Day')}, {c.q('Model')}", ([] if user_id is None else [user_id]) + [from_, to])
            return [{"day": str(r["Day"]), "model": str(r["Model"]), **_totals(r)} for r in rows]

        return await self.s.session(go)

    async def by_user(self, from_: str, to: str, paging: PageRequest) -> dict[str, Any]:
        async def go(c: _Ctx) -> dict[str, Any]:
            where = f"{c.q('At')} >= ? AND {c.q('At')} < ?"
            total = _n((await c.db.query(f"SELECT COUNT(*) AS n FROM (SELECT {c.q('UserId')} FROM {c.t('Usage')} WHERE {where} GROUP BY {c.q('UserId')}) AS u", [from_, to]))[0]["n"])
            page_sql, page_params = _paging(c.db.dialect, paging)
            rows = await c.db.query(
                f"SELECT {c.q('UserId')}, {_sums(c.q)} FROM {c.t('Usage')} WHERE {where} GROUP BY {c.q('UserId')} ORDER BY SUM({c.q('Billable')}) DESC, {c.q('UserId')}{page_sql}",
                [from_, to, *page_params])
            return {"items": [{"userId": str(r["UserId"]), **_totals(r)} for r in rows], "total": total}

        return await self.s.session(go)
